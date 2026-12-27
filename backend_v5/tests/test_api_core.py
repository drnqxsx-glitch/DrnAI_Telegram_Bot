import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from starlette.requests import Request

import api_server as api

def setup_module():
    api.init_api_schema()

def test_health_uses_existing_core():
    result=asyncio.run(api.health())
    assert result["ok"] is True
    assert result["api_version"]=="5.3.4"
    assert result["core_version"]=="4.1.39"
    assert api.app.version=="5.3.4"

def test_subscription_prices_and_max_bonus_follow_current_price():
    from decimal import Decimal
    assert api.core.SUBSCRIPTION_PRICES_TOMAN == {
        "go": 99_000, "plus": 299_000, "pro": 599_000, "max": 999_000
    }
    for plan, price in api.core.SUBSCRIPTION_PRICES_TOMAN.items():
        multiplier = Decimal("1.25") if plan == "max" else Decimal("1")
        expected = api.core.toman_to_wallet_tenths(Decimal(price) * multiplier)
        assert api.core.subscription_grant_tenths(plan) == expected
    for plan in ("free", "go", "plus", "pro", "max"):
        assert api.core.subscription_plan_detail_text(plan).count("• ") == 6


def test_latest_usage_matches_actual_model_after_failover():
    uid=987654320
    started=api.now_iso()
    with api.db() as c:
        c.execute("""INSERT INTO usage
            (ts,user_id,provider,model,kind,prompt_tokens,completion_tokens,total_tokens,
             estimated_cost_usd,status,detail,actual_cost_credits,actual_cost_toman,cost_source,provider_request_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (api.now_iso(),uid,"kaya","anthropic/claude-haiku-5.5","text",20,57,77,
             None,"ok","model_failover",None,None,None,"test-response"))
        c.execute("""INSERT INTO paid_ledger
            (ts,user_id,kind,model,source,provider_cost_toman,sale_tenths,profit_tenths,detail)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (api.now_iso(),uid,"text","anthropic/claude-haiku-5.5","test",100.0,123,23,""))
    result=api.latest_usage(uid,"text","requested-model-that-failed-over",started)
    assert result is not None
    assert result["model_id"]=="anthropic/claude-haiku-5.5"
    assert result["tokens"]==77
    assert result["deducted"]==12.3
    assert result["charge_status"]=="charged"

def test_editing_user_message_discards_stale_following_turns():
    uid = 778899001
    conv_id = "edit-message-regression"
    stamp = api.now_iso()
    with api.db() as c:
        c.execute(
            """INSERT OR REPLACE INTO app_conversations
               (id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at,archived)
               VALUES(?,?, 'Edit test', '', '', '', ?, ?, 0)""",
            (conv_id, uid, stamp, stamp),
        )
        c.execute("DELETE FROM app_conversation_messages WHERE conversation_id=?", (conv_id,))
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'user', 'old prompt', '', ?)""",
            (conv_id, uid, stamp),
        )
        message_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'assistant', 'stale answer', '', ?)""",
            (conv_id, uid, stamp),
        )
    result = asyncio.run(api.edit_conversation_message(
        conv_id, message_id, api.MessageEditIn(content="updated prompt"), {"user_id": uid}
    ))
    assert result == {"updated": True, "discarded_following_messages": 1}
    with api.db() as c:
        rows = c.execute(
            "SELECT role,content FROM app_conversation_messages WHERE conversation_id=? ORDER BY id",
            (conv_id,),
        ).fetchall()
    assert [(row["role"], row["content"]) for row in rows] == [("user", "updated prompt")]


def test_edit_message_rejects_assistant_message():
    uid = 778899002
    conv_id = "edit-assistant-regression"
    stamp = api.now_iso()
    with api.db() as c:
        c.execute(
            """INSERT OR REPLACE INTO app_conversations
               (id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at,archived)
               VALUES(?,?, 'Edit test', '', '', '', ?, ?, 0)""",
            (conv_id, uid, stamp, stamp),
        )
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'assistant', 'assistant response', '', ?)""",
            (conv_id, uid, stamp),
        )
        message_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    try:
        asyncio.run(api.edit_conversation_message(
            conv_id, message_id, api.MessageEditIn(content="tampered"), {"user_id": uid}
        ))
        raise AssertionError("assistant message editing must be rejected")
    except api.HTTPException as exc:
        assert exc.status_code == 403


def test_project_is_attached_to_new_conversation_and_restored():
    uid = 778899003
    project = asyncio.run(api.create_project(
        api.ProjectIn(title="Release workspace", description="Regression test"),
        {"user_id": uid},
    ))
    conversation = asyncio.run(api.create_conversation(
        api.ConversationIn(title="Scoped chat", project_id=project["id"]),
        {"user_id": uid},
    ))
    loaded = asyncio.run(api.get_conversation(conversation["id"], {"user_id": uid}))
    assert loaded["conversation"]["project_id"] == project["id"]
    assert loaded["conversation"]["title"] == "Scoped chat"


def test_user_cannot_attach_another_users_project_to_conversation():
    owner_uid = 778899004
    other_uid = 778899005
    project = asyncio.run(api.create_project(
        api.ProjectIn(title="Private workspace"),
        {"user_id": owner_uid},
    ))
    try:
        asyncio.run(api.create_conversation(
            api.ConversationIn(title="Unauthorized", project_id=project["id"]),
            {"user_id": other_uid},
        ))
        raise AssertionError("cross-account project assignment must be rejected")
    except api.HTTPException as exc:
        assert exc.status_code == 404


def test_branch_copies_only_selected_history_prefix_and_preserves_workspace():
    uid = 778899006
    project = asyncio.run(api.create_project(
        api.ProjectIn(title="Branch workspace"),
        {"user_id": uid},
    ))
    conversation = asyncio.run(api.create_conversation(
        api.ConversationIn(title="Original", project_id=project["id"], model_id="drn-auto"),
        {"user_id": uid},
    ))
    stamp = api.now_iso()
    with api.db() as c:
        for role, content in [("user", "first"), ("assistant", "answer"), ("user", "second")]:
            c.execute(
                """INSERT INTO app_conversation_messages
                   (conversation_id,user_id,role,content,model_id,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (conversation["id"], uid, role, content, "drn-auto", stamp),
            )
        selected_id = c.execute(
            "SELECT id FROM app_conversation_messages WHERE conversation_id=? ORDER BY id LIMIT 1 OFFSET 1",
            (conversation["id"],),
        ).fetchone()["id"]
    result = asyncio.run(api.branch_conversation(
        conversation["id"], api.MessageBranchIn(message_id=selected_id), {"user_id": uid}
    ))
    branch = asyncio.run(api.get_conversation(result["id"], {"user_id": uid}))
    assert result["copied_messages"] == 2
    assert branch["conversation"]["project_id"] == project["id"]
    assert [row["content"] for row in branch["messages"]] == ["first", "answer"]


def test_branch_rejects_messages_from_other_conversations():
    uid = 778899007
    first = asyncio.run(api.create_conversation(api.ConversationIn(), {"user_id": uid}))
    second = asyncio.run(api.create_conversation(api.ConversationIn(), {"user_id": uid}))
    stamp = api.now_iso()
    with api.db() as c:
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'user', 'private message', '', ?)""",
            (first["id"], uid, stamp),
        )
        foreign_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    try:
        asyncio.run(api.branch_conversation(
            second["id"], api.MessageBranchIn(message_id=foreign_id), {"user_id": uid}
        ))
        raise AssertionError("a message from another conversation must not be copied")
    except api.HTTPException as exc:
        assert exc.status_code == 404


def test_message_feedback_is_saved_and_can_be_changed():
    uid = 778899008
    conversation = asyncio.run(api.create_conversation(api.ConversationIn(), {"user_id": uid}))
    stamp = api.now_iso()
    with api.db() as c:
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'assistant', 'answer', '', ?)""",
            (conversation["id"], uid, stamp),
        )
        message_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    first = asyncio.run(api.message_feedback(
        conversation["id"], message_id, api.MessageFeedbackIn(rating="up"), {"user_id": uid}
    ))
    second = asyncio.run(api.message_feedback(
        conversation["id"], message_id, api.MessageFeedbackIn(rating="down"), {"user_id": uid}
    ))
    assert first == {"saved": True, "rating": "up"}
    assert second == {"saved": True, "rating": "down"}
    with api.db() as c:
        rows = c.execute(
            "SELECT rating FROM app_message_feedback WHERE user_id=? AND conversation_id=? AND message_id=?",
            (uid, conversation["id"], message_id),
        ).fetchall()
    assert len(rows) == 1 and rows[0]["rating"] == "down"


def test_message_feedback_rejects_user_messages():
    uid = 778899009
    conversation = asyncio.run(api.create_conversation(api.ConversationIn(), {"user_id": uid}))
    stamp = api.now_iso()
    with api.db() as c:
        c.execute(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,created_at)
               VALUES(?,?, 'user', 'prompt', '', ?)""",
            (conversation["id"], uid, stamp),
        )
        message_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    try:
        asyncio.run(api.message_feedback(
            conversation["id"], message_id, api.MessageFeedbackIn(rating="up"), {"user_id": uid}
        ))
        raise AssertionError("feedback on user messages must be rejected")
    except api.HTTPException as exc:
        assert exc.status_code == 403


def test_telegram_pair_code_creates_session():
    code="12345678"
    uid=556677889
    with api.db() as c:
        c.execute("INSERT INTO app_pair_codes(code_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
            (hashlib.sha256(code.encode()).hexdigest(),uid,
             (datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat(),
             datetime.now(timezone.utc).isoformat()))
    scope={"type":"http","method":"POST","path":"/v1/auth/pair","headers":[],"client":("127.0.0.1",1234),"server":("127.0.0.1",8765),"scheme":"http","query_string":b""}
    request=Request(scope)
    result=asyncio.run(api.auth_pair(api.PairIn(code=code),request,None))
    assert result["user_id"]==uid
    assert len(result["access_token"])>=40
    assert api._session_from_token(result["access_token"])["user_id"]==uid

def test_account_merge_preserves_wallet_and_history():
    source,target=88001122,88001123
    with api.db() as c:
        c.execute("INSERT OR REPLACE INTO wallets(user_id,balance_tenths,purchased_tenths,spent_tenths,text_messages,image_count) VALUES(?,?,?,?,?,?)",
                  (source,1000,1500,500,2,1))
        c.execute("INSERT OR REPLACE INTO wallets(user_id,balance_tenths,purchased_tenths,spent_tenths,text_messages,image_count) VALUES(?,?,?,?,?,?)",
                  (target,2000,2500,500,3,2))
        c.execute("INSERT INTO app_projects(id,user_id,title,description,instructions,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  ("merge-project",source,"Project","","",api.now_iso(),api.now_iso()))
        c.execute("INSERT OR REPLACE INTO subscription_daily_usage(user_id,day,text_count,image_count,image_analysis_count) VALUES(?,?,?,?,?)",
                  (source,api.core.tehran_day(),4,2,1))
        c.execute("INSERT OR REPLACE INTO subscription_daily_usage(user_id,day,text_count,image_count,image_analysis_count) VALUES(?,?,?,?,?)",
                  (target,api.core.tehran_day(),3,1,2))
    api.merge_accounts(source,target)
    with api.db() as c:
        wallet=c.execute("SELECT * FROM wallets WHERE user_id=?",(target,)).fetchone()
        project=c.execute("SELECT user_id FROM app_projects WHERE id='merge-project'").fetchone()
        old=c.execute("SELECT 1 FROM wallets WHERE user_id=?",(source,)).fetchone()
    assert wallet["balance_tenths"]==3000
    assert wallet["purchased_tenths"]==4000
    assert project["user_id"]==target
    with api.db() as c:
        usage=c.execute("SELECT text_count,image_count,image_analysis_count FROM subscription_daily_usage WHERE user_id=? AND day=?",
                        (target,api.core.tehran_day())).fetchone()
    assert usage["text_count"]==7
    assert usage["image_count"]==3
    assert usage["image_analysis_count"]==3
    assert old is None


def test_image_analysis_quota_is_independent_from_text_and_generation():
    uid=991122334
    api.core.subscription_set_plan(uid,"go",days=30)
    text_ok,text_limit,_=api.core.reserve_subscription_quota(uid,"text")
    vision_ok,vision_limit,_=api.core.reserve_subscription_quota(uid,"image_analysis")
    assert text_ok is True and text_limit==30
    assert vision_ok is True and vision_limit==30
    text_used,generation_used=api.core.subscription_usage(uid)
    assert text_used==1
    assert generation_used==0
    with api.db() as c:
        row=c.execute("SELECT image_analysis_count FROM subscription_daily_usage WHERE user_id=? AND day=?",
                      (uid,api.core.tehran_day())).fetchone()
    assert row["image_analysis_count"]==1


def test_free_image_analysis_has_ten_independent_daily_uses():
    uid=991122335
    assert api.core.free_daily_left(uid,"image_analysis")==10
    api.core.free_usage_add(uid,"image_analysis")
    assert api.core.free_daily_left(uid,"image_analysis")==9
    assert api.core.free_daily_left(uid,"text")==api.core.FREE_TEXT_DAILY_LIMIT



def test_automatic_free_router_has_five_distinct_fallback_endpoints():
    pool=api.core.AUTO_FREE_MODEL_POOL
    assert len(pool)==5
    assert len(set(pool))==5
    assert len({model for _,model in pool})==5
    assert api.core.free_alternates(*pool[0])==list(pool[1:])


def test_automatic_free_router_excludes_the_current_endpoint():
    first=api.core.AUTO_FREE_MODEL_POOL[2]
    alternatives=api.core.free_alternates(*first)
    assert len(alternatives)==4
    assert first not in alternatives
    assert set(alternatives).issubset(set(api.core.AUTO_FREE_MODEL_POOL))


def test_subscription_prices_match_approved_30_day_catalog():
    assert api.core.SUBSCRIPTION_PRICES_TOMAN == {
        "go": 99_000,
        "plus": 299_000,
        "pro": 599_000,
        "max": 999_000,
    }
    assert api.core.SUBSCRIPTION_DAYS == 30
    assert api.core.subscription_grant_tenths("go") == api.core.toman_to_wallet_tenths(99_000)
    assert api.core.subscription_grant_tenths("plus") == api.core.toman_to_wallet_tenths(299_000)
    assert api.core.subscription_grant_tenths("pro") == api.core.toman_to_wallet_tenths(599_000)
    assert api.core.subscription_grant_tenths("max") == api.core.toman_to_wallet_tenths(999_000 * 1.25)


def test_subscription_memory_window_scales_by_plan():
    assert api.subscription_memory_window("free") == 6
    assert api.subscription_memory_window("go") == 10
    assert api.subscription_memory_window("plus") == 14
    assert api.subscription_memory_window("pro") == 18
    assert api.subscription_memory_window("max") == 24


def test_plan_quotas_use_three_independent_counters():
    assert api.core.subscription_limits("free") == (10, 10, 1)
    assert api.core.subscription_limits("go") == (30, 30, 3)
    assert api.core.subscription_limits("plus") == (50, 50, 5)
    assert api.core.subscription_limits("pro") == (150, 150, 15)
    assert api.core.subscription_limits("max") == (300, 300, 30)
    assert api.core.KAYA_GO_IMAGE_IDS == set()
    assert "google/gemini-3.1-flash-lite-image" in api.core.KAYA_PLUS_IMAGE_IDS
    assert "google/gemini-nano-banana-3" in api.core.KAYA_PRO_IMAGE_IDS
    uid = 991122337
    api.core.subscription_set_plan(uid, "go", days=30)
    assert not api.core.subscription_model_allowed(uid, "google/gemini-3.1-flash-lite-image", "image")
    api.core.subscription_set_plan(uid, "plus", days=30)
    assert api.core.subscription_model_allowed(uid, "google/gemini-3.1-flash-lite-image", "image")
    assert "openai/gpt-5.4-image-2" in api.core.KAYA_MAX_IMAGE_IDS


def test_plans_api_exposes_the_new_prices_and_existing_daily_quotas():
    uid = 991122336
    result = asyncio.run(api.plans({"user_id": uid}))
    plans = {item["id"]: item for item in result["plans"]}
    assert {key: plans[key]["price_toman"] for key in ("go", "plus", "pro", "max")} == {
        "go": 99_000, "plus": 299_000, "pro": 599_000, "max": 999_000,
    }
    expected = {
        "free": (10, 10, 1),
        "go": (30, 30, 3), "plus": (50, 50, 5),
        "pro": (150, 150, 15), "max": (300, 300, 30),
    }
    for plan_id, (text_limit, analysis_limit, generation_limit) in expected.items():
        assert plans[plan_id]["daily_text"] == text_limit
        assert plans[plan_id]["daily_image_analysis"] == analysis_limit
        assert plans[plan_id]["daily_image_generation"] == generation_limit


def test_kaya_model_lock_serializes_independent_backend_requests():
    async def scenario():
        acquired = asyncio.Event()
        async def waiter():
            async with api.core.kaya_lock("test/shared-model-lock"):
                acquired.set()
        async with api.core.kaya_lock("test/shared-model-lock"):
            task = asyncio.create_task(waiter())
            await asyncio.sleep(0.15)
            assert not acquired.is_set()
        await asyncio.wait_for(task, timeout=2)
        assert acquired.is_set()
    asyncio.run(scenario())


def test_backend_and_telegram_import_the_exact_same_core_module():
    import bot
    assert api.core is bot
    assert api.core.BOT_VERSION == "4.1.39"
    assert api.core.__file__.replace("\\\\", "/").endswith("android_backend/shared_core.py")
    assert bot.BOT_RELEASE_VERSION == "4.1.36"
