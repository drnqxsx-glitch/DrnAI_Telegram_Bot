"""Subscription quota and entitlement regression tests."""
import unittest, os, tempfile
from datetime import datetime, timezone
import bot

_test_dir = tempfile.mkdtemp(prefix="drnai_sub_tests_")
bot.DB_PATH = os.path.join(_test_dir, "subscriptions.sqlite3")
bot.init_db()
bot.init_lang_db()
bot.init_admin_db()

class SubscriptionTests(unittest.TestCase):
    def test_free_text_without_provider_token_usage_still_consumes_credits(self):
        uid = 812399
        stamp = datetime.now(timezone.utc).isoformat()
        try:
            with bot.db() as c:
                c.execute("DELETE FROM usage WHERE user_id=?", (uid,))
                c.execute("""INSERT INTO usage
                    (ts,user_id,provider,model,kind,prompt_tokens,completion_tokens,total_tokens,
                     estimated_cost_usd,status,detail,actual_cost_credits,actual_cost_toman,cost_source,provider_request_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (stamp,uid,"free","free-model","text",0,0,0,None,"ok","",None,None,None,"free-zero-token-test"))
            snapshot = bot.usage_credit_snapshot(uid)
            self.assertEqual(snapshot["plan"], "free")
            self.assertEqual(snapshot["windows"]["6h"]["requests"], 1)
            self.assertEqual(snapshot["windows"]["6h"]["weighted_credits"], 4000)
            self.assertEqual(snapshot["windows"]["24h"]["weighted_credits"], 4000)
        finally:
            with bot.db() as c:
                c.execute("DELETE FROM usage WHERE user_id=?", (uid,))

    def test_exact_daily_limits(self):
        self.assertEqual(bot.subscription_limits("free"), (10, 1))
        self.assertEqual(bot.subscription_limits("plus"), (50, 5))
        self.assertEqual(bot.subscription_limits("pro"), (150, 15))
        self.assertEqual(bot.FREE_TEXT_DAILY_LIMIT, 10)
        self.assertEqual(bot.FREE_IMAGE_DAILY_LIMIT, 1)
        uid = 812300
        bot.free_usage_add(uid, "text")
        bot.free_usage_add(uid, "image")
        self.assertEqual(bot.subscription_usage(uid), (1, 1))

    def test_plus_model_allowlist_and_pro_upgrade(self):
        uid = 812301
        bot.subscription_set_plan(uid, "plus", 30)
        self.assertTrue(bot.subscription_model_allowed(uid, "openai/gpt-6-luna", "text"))
        self.assertTrue(bot.subscription_model_allowed(uid, "deepseek/deepseek-v4.1-flash-1017", "text"))
        self.assertFalse(bot.subscription_model_allowed(uid, "openai/gpt-6.3-astra", "text"))
        self.assertTrue(bot.subscription_model_allowed(uid, "google/gemini-3.1-flash-lite-image", "image"))
        self.assertFalse(bot.subscription_model_allowed(uid, "google/gemini-nano-banana-3", "image"))
        bot.subscription_set_plan(uid, "pro", 30)
        self.assertEqual(bot.current_subscription_plan(uid), "pro")
        self.assertTrue(bot.subscription_model_allowed(uid, "openai/gpt-6.3-astra", "text"))
        self.assertTrue(bot.subscription_model_allowed(uid, "anthropic/claude-sonnet-5.6", "text"))
        self.assertTrue(bot.subscription_model_allowed(uid, "google/gemini-nano-banana-3", "image"))

    def test_model_selection_reports_exact_required_plan(self):
        self.assertEqual(bot.subscription_model_required_plan("openai/gpt-6-luna", "text"), "plus")
        self.assertEqual(bot.subscription_model_required_plan("openai/gpt-6.3-astra", "text"), "pro")
        self.assertEqual(bot.subscription_model_required_plan("google/gemini-3.1-flash-lite-image", "image"), "plus")
        self.assertEqual(bot.subscription_model_required_plan("google/gemini-nano-banana-3", "image"), "pro")
        self.assertIn("Plus", bot.subscription_required_message("openai/gpt-6-luna", "text", "en"))
        self.assertIn("Pro", bot.subscription_required_message("openai/gpt-6.3-astra", "text", "en"))

    def test_daily_quota_reserve_and_release(self):
        uid = 812302
        bot.subscription_set_plan(uid, "plus", 30)
        for _ in range(50):
            self.assertTrue(bot.reserve_subscription_quota(uid, "text")[0])
        self.assertFalse(bot.reserve_subscription_quota(uid, "text")[0])
        self.assertEqual(bot.subscription_usage(uid)[0], 50)
        bot.release_subscription_quota(uid, "text")
        self.assertEqual(bot.subscription_usage(uid)[0], 49)
        for _ in range(5):
            self.assertTrue(bot.reserve_subscription_quota(uid, "image")[0])
        self.assertFalse(bot.reserve_subscription_quota(uid, "image")[0])

    def test_subscription_payment_activates_once(self):
        uid = 812303
        now = datetime.now(timezone.utc).isoformat()
        with bot.db() as c:
            cur = c.execute("INSERT INTO payment_requests(user_id,tokens,amount_rial,status,reference,created_at,plan) VALUES(?,0,100000,'awaiting_payment','',?,'plus')", (uid, now))
            req_id = cur.lastrowid
        self.assertTrue(bot.credit_gateway_payment(req_id, "SUBREF"))
        self.assertFalse(bot.credit_gateway_payment(req_id, "SUBREF"))
        self.assertEqual(bot.current_subscription_plan(uid), "plus")


    def test_nsfw_lock_defaults_on_and_can_be_disabled(self):
        uid = 812304
        self.assertTrue(bot.subscription_nsfw_locked(uid))
        bot.subscription_set_plan(uid, "pro", 30)
        self.assertTrue(bot.subscription_nsfw_locked(uid))
        with bot.db() as c:
            c.execute("UPDATE subscriptions SET nsfw_text_locked=0 WHERE user_id=?", (uid,))
        self.assertFalse(bot.subscription_nsfw_locked(uid))
        self.assertTrue(bot.subscription_nsfw_locked(uid, "image"))
        self.assertTrue(bot.subscription_model_allowed(uid, "google/gemini-3.1-flash-lite-image", "image"))

    def test_image_model_allowlist_is_exact(self):
        self.assertEqual(bot.KAYA_PLUS_IMAGE_IDS, {"google/gemini-3.1-flash-lite-image"})
        self.assertIn("google/gemini-nano-banana-3", bot.KAYA_PRO_IMAGE_IDS)
        self.assertIn("google/gemini-3.1-flash-lite-image", bot.KAYA_PLUS_IMAGE_IDS)


    def test_other_synced_catalog_models_are_hidden_and_denied_even_to_pro(self):
        uid = 812305
        model = "example/provider-text-model"
        with bot.db() as c:
            c.execute("INSERT OR REPLACE INTO kaya_model_rates(model,input_toman_m,output_toman_m,source,synced_at) VALUES(?,1,1,'test','2026-12-23')", (model,))
        ids = [mid for mid, _ in bot.get_kaya_fixed_models("fa")]
        self.assertNotIn(model, ids)
        self.assertEqual(len(ids), 8)
        bot.subscription_set_plan(uid, "plus", 30)
        self.assertFalse(bot.subscription_model_allowed(uid, model, "text"))
        bot.subscription_set_plan(uid, "pro", 30)
        self.assertFalse(bot.subscription_model_allowed(uid, model, "text"))


    def test_subscription_payment_rolls_back_invoice_when_activation_fails(self):
        uid = 812306
        now = datetime.now(timezone.utc).isoformat()
        with bot.db() as c:
            cur = c.execute(
                "INSERT INTO payment_requests(user_id,tokens,amount_rial,status,reference,created_at,plan) "
                "VALUES(?,0,100000,'awaiting_payment','',?,'plus')",
                (uid, now),
            )
            req_id = cur.lastrowid
            c.execute(
                "CREATE TRIGGER reject_test_subscription BEFORE INSERT ON subscriptions "
                f"WHEN NEW.user_id={uid} BEGIN SELECT RAISE(ABORT,'forced activation failure'); END"
            )
        with self.assertRaises(Exception):
            bot.credit_gateway_payment(req_id, "ATOMIC-FAIL")
        with bot.db() as c:
            status = c.execute("SELECT status FROM payment_requests WHERE id=?", (req_id,)).fetchone()[0]
            sub = c.execute("SELECT 1 FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
            c.execute("DROP TRIGGER reject_test_subscription")
        self.assertEqual(status, "awaiting_payment")
        self.assertIsNone(sub)

    def test_horde_failure_refunds_paid_quota_once_on_original_day(self):
        uid = 812307
        bot.subscription_set_plan(uid, "plus", 30)
        original_day = bot.tehran_day()
        self.assertTrue(bot.reserve_subscription_quota(uid, "image")[0])
        self.assertEqual(bot.subscription_usage(uid)[1], 1)
        bot.save_horde_job("paid-fail-1", uid, uid, "model", "prompt")
        with bot.db() as c:
            job = c.execute("SELECT * FROM horde_jobs WHERE job_id=?", ("paid-fail-1",)).fetchone()
        self.assertEqual(job["quota_plan"], "plus")
        self.assertEqual(job["quota_day"], original_day)
        self.assertTrue(bot.claim_horde_job("paid-fail-1"))
        self.assertTrue(bot.fail_horde_job(job, "forced failure"))
        self.assertFalse(bot.fail_horde_job(job, "duplicate failure"))
        with bot.db() as c:
            row = c.execute(
                "SELECT image_count FROM subscription_daily_usage WHERE user_id=? AND day=?",
                (uid, original_day),
            ).fetchone()
        self.assertEqual(row[0], 0)

    def test_horde_poll_network_error_keeps_submitted_job_and_paid_quota_pending(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        uid = 812310
        bot.subscription_set_plan(uid, "plus", 30)
        self.assertTrue(bot.reserve_subscription_quota(uid, "image")[0])

        class Response:
            status_code = 200
            def json(self):
                return {"id": "poll-network-error"}

        class Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def post(self, *args, **kwargs):
                return Response()

        with patch.object(bot.httpx, "AsyncClient", side_effect=lambda *a, **k: Client()), \
             patch.object(bot, "horde_check_job", AsyncMock(side_effect=RuntimeError("temporary network error"))), \
             patch.object(bot, "HORDE_TIMEOUT_SECONDS", 30), \
             patch.object(bot.asyncio, "sleep", AsyncMock()):
            with self.assertRaises(bot.HordePendingError):
                asyncio.run(bot.image_generate("test prompt", "model", user_id=uid, chat_id=uid))

        with bot.db() as c:
            job = c.execute("SELECT status,quota_plan,quota_day FROM horde_jobs WHERE job_id=?",
                            ("poll-network-error",)).fetchone()
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["quota_plan"], "plus")
        self.assertEqual(bot.subscription_usage(uid)[1], 1)

    def test_subscription_quota_release_uses_reservation_day(self):
        uid = 812308
        bot.subscription_set_plan(uid, "plus", 30)
        old_day = "2026-01-02"
        with bot.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO subscription_daily_usage(user_id,day,text_count,image_count) VALUES(?,?,0,1)",
                (uid, old_day),
            )
        bot.release_subscription_quota(uid, "image", old_day)
        with bot.db() as c:
            row = c.execute(
                "SELECT image_count FROM subscription_daily_usage WHERE user_id=? AND day=?",
                (uid, old_day),
            ).fetchone()
        self.assertEqual(row[0], 0)

    def test_duplicate_horde_save_does_not_reset_finished_job(self):
        uid = 812309
        bot.save_horde_job("same-job", uid, uid, "model", "prompt")
        self.assertTrue(bot.claim_horde_job("same-job"))
        self.assertTrue(bot.finish_horde_job("same-job", "ok", "done"))
        bot.save_horde_job("same-job", uid, uid, "model", "prompt-again")
        with bot.db() as c:
            status = c.execute("SELECT status FROM horde_jobs WHERE job_id=?", ("same-job",)).fetchone()[0]
        self.assertEqual(status, "ok")

if __name__ == "__main__":
    unittest.main()
