"""Offline tests for money, history and admin logic. Run: python -m unittest discover tests"""
import asyncio, os, sys, tempfile, unittest
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.mkdtemp()
# Always a temporary database: the tests must never touch the real wallet data.
os.environ.update(TELEGRAM_BOT_TOKEN="1:test", ADMIN_ID="7", ADMIN_PASSWORD="pw",
                  DB_PATH=os.path.join(_tmp, "test.sqlite3"), BACKUP_DIR=os.path.join(_tmp, "backups"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot

bot.DB_PATH = os.environ["DB_PATH"]
bot.BACKUP_DIR = os.environ["BACKUP_DIR"]
bot.ADMIN_ID, bot.ADMIN_PASSWORD = 7, "pw"
bot.init_db(); bot.init_lang_db(); bot.init_admin_db()

def balance(uid):
    return int(bot.wallet_balance(uid)["balance_tenths"])

class Core(unittest.TestCase):
    def test_reservation_returns_after_crash(self):
        bot.wallet_add_tokens(1, 100, "t")
        self.assertTrue(bot.wallet_reserve(1, 400, "text", "r"))
        bot.recover_wallet_holds()
        self.assertEqual(balance(1), 1000)

    def test_gateway_credit_only_once(self):
        rid, _ = bot.wallet_create_payment(2, 50)
        self.assertTrue(bot.credit_gateway_payment(rid, "A"))
        self.assertFalse(bot.credit_gateway_payment(rid, "A"))
        self.assertEqual(balance(2), 500)

    def test_gift_is_not_a_purchase(self):
        bot.wallet_add_tokens(3, 5, "g", kind="gift")
        self.assertEqual(bot.wallet_balance(3)["purchased_tenths"], 0)

    def test_history_survives_restart_and_can_be_cleared(self):
        ctx = MagicMock(); ctx.user_data = {}
        for i in range(10):
            bot.save_history(4, "kaya", f"q{i}", f"a{i}")
        history = bot.get_history(ctx, 4, "kaya")
        self.assertEqual(history[-1]["content"], "a9")
        self.assertLessEqual(len(history), 12)
        bot.clear_history(ctx, 4); ctx.user_data = {}
        self.assertEqual(bot.get_history(ctx, 4, "kaya"), [])

    def test_backup_has_no_chat_text(self):
        import sqlite3
        bot.save_history(5, "kaya", "secret", "answer")
        con = sqlite3.connect(bot.make_backup())
        self.assertEqual(con.execute("SELECT COUNT(*) FROM chat_history").fetchone()[0], 0)
        con.close()

    def test_queued_image_delivered_once(self):
        bot.save_horde_job("j1", 6, 6, "m", "p")
        app = MagicMock(); app.bot.send_photo = AsyncMock()
        with patch.object(bot, "horde_check_job", AsyncMock(return_value={"state": "done", "image": "https://x/y.png"})):
            asyncio.run(bot.deliver_horde_jobs(app)); asyncio.run(bot.deliver_horde_jobs(app))
        self.assertEqual(app.bot.send_photo.await_count, 1)

    def test_failed_delivery_is_retried_and_failed_job_refunds_quota(self):
        bot.save_horde_job("j2", 8, 8, "m", "p"); bot.free_usage_add(8, "image")
        app = MagicMock(); app.bot.send_photo = AsyncMock(side_effect=RuntimeError("net")); app.bot.send_message = AsyncMock()
        with patch.object(bot, "horde_check_job", AsyncMock(return_value={"state": "done", "image": "https://x"})):
            asyncio.run(bot.deliver_horde_jobs(app))
        self.assertEqual(len(bot.pending_horde_jobs(8)), 1)
        with patch.object(bot, "horde_check_job", AsyncMock(return_value={"state": "faulted", "detail": "x"})):
            asyncio.run(bot.deliver_horde_jobs(app))
        self.assertEqual(bot.free_usage_count(8, "image"), 0)


    def test_wallet_route_shows_drntoken_balance(self):
        text = bot.wallet_text(99, "fa")
        self.assertIn("کیف پول توکن Drn", text)
        self.assertIn("موجودی", text)
        self.assertIn("هزینه مدل", text)


    def test_batch_image_ids_are_normalized_for_sync_generation(self):
        self.assertEqual(
            bot.kaya_image_execution_model("google/gemini-3.1-flash-lite-image:batch"),
            "google/gemini-3.1-flash-lite-image",
        )
        self.assertEqual(
            bot.kaya_image_execution_model("google/gemini-nano-banana-3:batch"),
            "google/gemini-nano-banana-3",
        )
        self.assertEqual(
            bot.kaya_image_execution_model("google/gemini-nano-banana-3"),
            "google/gemini-nano-banana-3",
        )

    def test_admin_session(self):
        self.assertFalse(bot.admin_session_active(7))
        bot.admin_session_start(7)
        self.assertTrue(bot.admin_session_active(7))

class SharedCoreIntegration(unittest.TestCase):
    def test_release_and_shared_core_versions_are_synchronized(self):
        self.assertEqual(bot.BOT_RELEASE_VERSION, "4.1.44")
        self.assertEqual(bot.BOT_VERSION, "4.2.3")

    def test_bot_entrypoint_uses_shared_core(self):
        self.assertTrue(bot.__file__.replace("\\", "/").endswith("android_backend/shared_core.py"))
        self.assertEqual(bot.BOT_VERSION, "4.1.40")
        self.assertEqual(bot.BOT_RELEASE_VERSION, "4.1.43")

    def test_kaya_catalog_404_is_optional_only_for_pagination(self):
        base = "https://kayaai.ir/models"
        self.assertTrue(bot._kaya_catalog_page_is_optional_404(404, base + "/page/12", base))
        self.assertFalse(bot._kaya_catalog_page_is_optional_404(404, base, base))
        self.assertFalse(bot._kaya_catalog_page_is_optional_404(500, base + "/page/12", base))

    def test_subscription_prices_match_android_428_baseline(self):
        self.assertEqual(bot.SUBSCRIPTION_PRICES_TOMAN, {
            "go": 99_000, "plus": 299_000, "pro": 599_000, "max": 999_000
        })


    def test_telegram_runtime_only_registers_pairing_and_admin_handlers(self):
        import inspect
        source = inspect.getsource(bot.main)
        self.assertIn('CommandHandler("app_pair"', source)
        self.assertIn('CommandHandler("admin"', source)
        self.assertNotIn('CommandHandler("start"', source)
        self.assertNotIn('CommandHandler("reset"', source)
        self.assertNotIn('CommandHandler("jobs"', source)
        self.assertNotIn('handle_photo)', source)
        self.assertNotIn('handle_document)', source)
        self.assertIn('filters.User(user_id=ADMIN_ID)', source)
        self.assertIn('pattern=r"^(admin_login|admin(?::|$)|payment:(approve|reject):)"', source)

    def test_telegram_callbacks_reject_non_admin_users(self):
        import inspect
        source = inspect.getsource(bot.menu_callback)
        self.assertIn('if user_id != ADMIN_ID:', source)
        self.assertIn('not admin_session_active(user_id)', source)


class AdminConsoleTests(unittest.TestCase):
    def test_admin_home_is_compact_and_bilingual(self):
        fa = bot.admin_panel_keyboard("fa").inline_keyboard
        en = bot.admin_panel_keyboard("en").inline_keyboard
        self.assertEqual(len(fa), 4)
        self.assertEqual(len(en), 4)
        fa_callbacks = [button.callback_data for row in fa for button in row]
        en_callbacks = [button.callback_data for row in en for button in row]
        self.assertIn("admin:section:users", fa_callbacks)
        self.assertIn("admin:section:finance", fa_callbacks)
        self.assertIn("admin:section:ai", fa_callbacks)
        self.assertIn("admin:section:system", fa_callbacks)
        self.assertIn("admin:lang:toggle", en_callbacks)

    def test_admin_sections_route_to_real_existing_operations(self):
        expected = {
            "users": {"admin:users:search", "admin:users:page:0"},
            "finance": {"admin:finance", "admin:payments:page:0", "admin:subs:page:0", "admin:audit:page:0"},
            "ai": {"admin:models", "admin:syncprices"},
            "system": {"admin:security", "admin:health", "admin:backup", "admin:help"},
        }
        for section, callbacks in expected.items():
            title, keyboard = bot._admin_section_view(section, "fa")
            self.assertTrue(title)
            actual = {button.callback_data for row in keyboard.inline_keyboard for button in row}
            self.assertTrue(callbacks.issubset(actual), section)
        with self.assertRaises(ValueError):
            bot._admin_section_view("missing", "en")

    def test_admin_language_toggle_is_session_protected(self):
        import inspect
        source = inspect.getsource(bot.menu_callback)
        self.assertIn('action == "admin:lang:toggle"', source)
        self.assertIn("set_user_lang(user_id, chosen_lang, context)", source)
        self.assertIn("not admin_session_active(user_id)", source)

    def test_admin_audit_log_is_persisted(self):
        bot._admin_audit(7, "test_action", 812399, "safe test detail")
        with bot.db() as c:
            row = c.execute("SELECT admin_id,action,target_user_id,details FROM admin_audit_log ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(tuple(row), (7, "test_action", 812399, "safe test detail"))

    def test_admin_reports_render_from_database(self):
        bot.wallet_add_tokens(812398, 12, "test seed", kind="gift")
        title, keyboard = bot._admin_user_detail(812398, "fa")
        self.assertIsNone(title)
        now = __import__("time").time()
        with bot.db() as c:
            c.execute("INSERT OR REPLACE INTO bot_users(user_id,username,first_name,first_seen,last_seen) VALUES(?,?,?,?,?)",
                      (812398, "admin_test", "Admin Test", now, now))
        title, keyboard = bot._admin_user_detail(812398, "fa")
        self.assertIn("پروفایل کاربر", title)
        self.assertIn("کیف پول", title)
        self.assertIn("گزارش مالی", bot._admin_finance_report("fa"))
        self.assertIn("مدل‌ها", bot._admin_models_report("fa"))
        self.assertIn("امنیت اپ", bot._admin_security_report("fa"))

    def test_admin_console_actions_are_session_gated(self):
        import inspect
        source = inspect.getsource(bot.menu_callback)
        for action in ("admin:users:page:", "admin:finance", "admin:payments:page:",
                       "admin:models", "admin:security", "admin:audit:page:",
                       "admin:wallet:adjust:", "admin:sessions:revoke:"):
            self.assertIn(action, source)
        self.assertIn("if user_id != ADMIN_ID:", source)
        self.assertIn("not admin_session_active(user_id)", source)


if __name__ == "__main__":
    unittest.main()
