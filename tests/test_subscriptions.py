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
    def test_exact_daily_limits(self):
        self.assertEqual(bot.subscription_limits("free"), (15, 1))
        self.assertEqual(bot.subscription_limits("plus"), (50, 5))
        self.assertEqual(bot.subscription_limits("pro"), (150, 15))
        self.assertEqual(bot.FREE_TEXT_DAILY_LIMIT, 15)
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
        self.assertTrue(bot.subscription_model_allowed(uid, "anthropic/claude-sonnet-5.5", "text"))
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
        bot.subscription_set_plan(uid, "plus", 30)
        self.assertTrue(bot.subscription_nsfw_locked(uid))
        with bot.db() as c:
            c.execute("UPDATE subscriptions SET nsfw_enabled=0 WHERE user_id=?", (uid,))
        self.assertFalse(bot.subscription_nsfw_locked(uid))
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
        self.assertEqual(len(ids), 4)
        bot.subscription_set_plan(uid, "plus", 30)
        self.assertFalse(bot.subscription_model_allowed(uid, model, "text"))
        bot.subscription_set_plan(uid, "pro", 30)
        self.assertFalse(bot.subscription_model_allowed(uid, model, "text"))

if __name__ == "__main__":
    unittest.main()
