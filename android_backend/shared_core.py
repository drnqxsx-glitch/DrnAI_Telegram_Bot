import os
import secrets
import hashlib
import hmac
import re
import json
import time
import asyncio
import contextvars
import sqlite3
import glob
import math
from html.parser import HTMLParser
from html import unescape
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING
from typing import Any

import httpx
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import TypeHandler
from telegram.ext import ExtBot
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)


# --- Persian UI emoji direction fix (3.7.17) -------------------------------
# In Persian UI strings, keep all emoji at the end of each line/sentence.
# Model-generated answers are excluded via ANSWER_MARK in the send wrapper below.
_FA_RE = re.compile(r"[\u0600-\u06FF]")
_EMOJI_RE = re.compile(
    r"(?:[\U0001F1E6-\U0001F1FF]{2}|"
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF]"
    r"[\uFE0E\uFE0F]?"
    r"(?:[\U0001F3FB-\U0001F3FF])?"
    r"(?:\u200D[\U0001F000-\U0001FAFF\u2600-\u27BF][\uFE0E\uFE0F]?(?:[\U0001F3FB-\U0001F3FF])?)*"
    r")"
)

def _fa_emoji_to_line_end(value):
    if not isinstance(value, str) or not _FA_RE.search(value) or not _EMOJI_RE.search(value):
        return value
    fixed = []
    for line in value.splitlines(keepends=True):
        ending = "\n" if line.endswith("\n") else ""
        body = line[:-1] if ending else line
        found = _EMOJI_RE.findall(body)
        if found:
            body = _EMOJI_RE.sub("", body)
            body = re.sub(r"[ \t]{2,}", " ", body).strip()
            body = body + (" " if body else "") + "".join(found)
        fixed.append(body + ending)
    return "".join(fixed)

# Normalize every inline-keyboard label at its source, including dynamically
# generated labels. Callback data and all other button options stay unchanged.
_InlineKeyboardButtonOriginal = InlineKeyboardButton
def InlineKeyboardButton(text, *args, **kwargs):
    return _InlineKeyboardButtonOriginal(_fa_emoji_to_line_end(text), *args, **kwargs)

# Normalize bot-authored UI messages/captions centrally. Preserve model answers
# carrying ANSWER_MARK, so the bot never rewrites users' requested AI output.
def _install_fa_emoji_outbound_fix():
    from telegram.ext import ExtBot as _ExtBot
    def _wrap_text_method(method_name, text_pos=None, text_key="text"):
        original = getattr(_ExtBot, method_name)
        async def wrapped(self, *args, **kwargs):
            args = list(args)
            candidate = kwargs.get(text_key)
            if candidate is None and text_pos is not None and len(args) > text_pos:
                candidate = args[text_pos]
            if isinstance(candidate, str) and "\u2063" not in candidate:
                candidate = _fa_emoji_to_line_end(candidate)
                if text_key in kwargs:
                    kwargs[text_key] = candidate
                elif text_pos is not None and len(args) > text_pos:
                    args[text_pos] = candidate
            return await original(self, *args, **kwargs)
        setattr(_ExtBot, method_name, wrapped)
    _ExtBot._drn_fa_emoji_fix_installed = True
    return _wrap_text_method


load_dotenv()

try:
    AI_RESPONSE_TIMEOUT_SECONDS = max(600, int(os.getenv("DRN_AI_RESPONSE_TIMEOUT_SECONDS", "600")))
except (TypeError, ValueError):
    AI_RESPONSE_TIMEOUT_SECONDS = 600

import logging
import subprocess

PERF_LOG = logging.getLogger("drn.performance")
REQUEST_TRACE_ID = contextvars.ContextVar("drn_request_trace_id", default="-")
STREAM_DELTA_CALLBACK = contextvars.ContextVar("drn_stream_delta_callback", default=None)
STREAM_CANCEL_EVENT = contextvars.ContextVar("drn_stream_cancel_event", default=None)
STREAM_DELTA_EMITTED = contextvars.ContextVar("drn_stream_delta_emitted", default=False)
BOT_VERSION = "4.2.3"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
INFERWAY_API_KEY = os.getenv("INFERWAY_API_KEY", "").strip()
KITANI_API_KEY = os.getenv("KITANI_API_KEY", "").strip()
HORDE_API_KEY = os.getenv("HORDE_API_KEY", "0000000000").strip()
APILLMFREE_API_KEY = os.getenv("APILLMFREE_API_KEY", "").strip()
KAYA_API_KEY = os.getenv("KAYA_API_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_usage.sqlite3")
ALERT_THRESHOLD_PERCENT = float(os.getenv("ALERT_THRESHOLD_PERCENT", "20"))
HORDE_CLIENT_AGENT = os.getenv("HORDE_CLIENT_AGENT", "drn-ai-bot:2.9:support@local")
HORDE_POLL_SECONDS = int(os.getenv("HORDE_POLL_SECONDS", "5"))
HORDE_TIMEOUT_SECONDS = int(os.getenv("HORDE_TIMEOUT_SECONDS", "600"))
HORDE_ALLOW_NSFW = False  # NSFW is locked by default; per-user Plus/Pro setting controls the UI gate.
TOKEN_PRICE_RIAL = max(1, int(os.getenv("TOKEN_PRICE_RIAL", "1000")))
# Fixed customer-facing 30-day subscription prices (Toman).
SUBSCRIPTION_PRICES_TOMAN = {"go": 199_000, "plus": 499_000, "pro": 999_000}
# Paid usage is included in subscription quotas; wallet balances are legacy financial records only.
SUBSCRIPTION_USAGE_ONLY = True
SUBSCRIPTION_DAYS = 30

# No hard-coded KayaAI model price fallback. Live subscription pricing uses actual account usage samples.
WALLET_TOMAN_PER_TOKEN = TOKEN_PRICE_RIAL / 10.0
PAID_TEXT_MAX_OUTPUT_TOKENS = None  # Per-plan KayaAI output caps are applied in the subscription request handler.
PAID_WEB_SEARCH_ENABLED = os.getenv("PAID_WEB_SEARCH_ENABLED", "1").strip() != "0"
PAID_WEB_SEARCH_MAX_RESULTS = max(1, min(8, int(os.getenv("PAID_WEB_SEARCH_MAX_RESULTS", "4"))))
PAID_WEB_SEARCH_TIMEOUT = max(8.0, min(30.0, float(os.getenv("PAID_WEB_SEARCH_TIMEOUT", "14.0"))))
PAID_WEB_SEARCH_QUERY_MODEL = os.getenv("PAID_WEB_SEARCH_QUERY_MODEL", "deepseek/deepseek-v4.1-flash-1017").strip()


# --- Profit rule -----------------------------------------------------------
# PROFIT_MODE=margin : profit is PROFIT_PERCENT of the SALE price (price = cost / 0.75 for 25%).
# PROFIT_MODE=markup : profit is PROFIT_PERCENT on top of COST     (price = cost * 1.25 for 25%).
PROFIT_PERCENT = float(os.getenv("PROFIT_PERCENT", "25"))
PROFIT_MODE = os.getenv("PROFIT_MODE", "margin").strip().lower()
if not math.isfinite(PROFIT_PERCENT):
    raise ValueError("PROFIT_PERCENT must be a finite number")
if PROFIT_MODE not in {"margin", "markup"}:
    raise ValueError("PROFIT_MODE must be either 'margin' or 'markup'")
if PROFIT_MODE == "margin" and not (0 < PROFIT_PERCENT < 100):
    raise ValueError("For margin mode, PROFIT_PERCENT must be greater than 0 and less than 100")
if PROFIT_MODE == "markup" and not (0 < PROFIT_PERCENT <= 1000):
    raise ValueError("For markup mode, PROFIT_PERCENT must be greater than 0 and at most 1000")

def kaya_credit_toman_rate():
    """Return only a verified synchronized KayaAI credit-to-Toman rate; never fall back to env estimates."""
    try:
        with db() as c:
            row = c.execute("SELECT toman_per_credit FROM kaya_credit_fx WHERE id=1 AND status='ok'").fetchone()
        if row:
            value = Decimal(str(row[0]))
            if value.is_finite() and Decimal("100") <= value <= Decimal("2000"):
                return value
    except Exception:
        pass
    return None


def apply_profit(provider_toman: float) -> Decimal:
    """Apply the single configured pricing rule to an authoritative provider cost."""
    cost = Decimal(str(provider_toman))
    percent = Decimal(str(PROFIT_PERCENT)) / Decimal("100")
    if not cost.is_finite() or cost < 0:
        raise ValueError("Invalid actual provider cost")
    if not percent.is_finite() or percent <= 0:
        raise ValueError("Invalid profit percentage")
    if PROFIT_MODE == "margin":
        if percent >= 1:
            raise ValueError("Gross margin must be below 100 percent")
        return cost / (Decimal("1") - percent)
    if PROFIT_MODE == "markup":
        return cost * (Decimal("1") + percent)
    raise ValueError("Invalid profit mode")


def toman_to_wallet_tenths(sale_toman: float) -> int:
    """Convert sale value to 0.1-Drn units using ceiling rounding."""
    sale = Decimal(str(sale_toman))
    unit = Decimal(str(TOKEN_PRICE_RIAL)) / Decimal("100")
    if not sale.is_finite() or sale < 0 or unit <= 0:
        raise ValueError("Invalid wallet conversion")
    return int((sale / unit).to_integral_value(rounding=ROUND_CEILING))

def kaya_model_rates(model):
    """Return only a successfully synchronized live catalog rate; never use estimates."""
    try:
        with db() as c:
            row = c.execute("SELECT input_toman_m, output_toman_m FROM kaya_model_rates WHERE model=?", (model,)).fetchone()
            sync = c.execute("SELECT status FROM kaya_price_sync WHERE id=1").fetchone()
        if row and float(row[0]) > 0 and float(row[1]) > 0 and sync and sync[0] == "ok":
            return float(row[0]), float(row[1])
    except Exception:
        pass
    return None

def kaya_charge_tenths(model, input_tokens, output_tokens):
    """Return wallet tenths (10 Toman each), targeting 25% gross margin."""
    rates = kaya_model_rates(model)
    if rates is None:
        raise RuntimeError(f"برای مدل {model} تعرفه معتبر تعریف نشده است؛ هزینه‌ای کسر نشد.")
    provider_toman = (
        max(0, int(input_tokens)) * rates[0]
        + max(0, int(output_tokens)) * rates[1]
    ) / 1_000_000
    return toman_to_wallet_tenths(apply_profit(provider_toman))

def usage_token_counts(usage):
    if not isinstance(usage, dict):
        return None
    inp = usage.get("prompt_tokens", usage.get("input_tokens"))
    out = usage.get("completion_tokens", usage.get("output_tokens"))
    if inp is None or out is None:
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
        if inp is None: inp = details.get("total_tokens")
        out_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
        if out is None: out = out_details.get("total_tokens")
    try:
        inp, out = int(inp), int(out)
    except (TypeError, ValueError):
        return None
    if inp < 0 or out < 0 or inp + out <= 0:
        return None
    return inp, out

def kaya_usage_usd_cost(usage):
    """Read KayaAI's per-request upstream inference cost, denominated in USD."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("cost_details") or {}
    candidates = [usage.get("cost")]
    if isinstance(details, dict):
        candidates.append(details.get("upstream_inference_cost"))
    for raw in candidates:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def kaya_usd_to_credits(cost_usd):
    """Convert upstream USD cost using the independently verified KayaAI credit ratio."""
    try:
        value = float(cost_usd) * KAYA_CREDITS_PER_USD
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def kaya_cost_to_wallet_tenths(usage):
    """Convert KayaAI's actual USD usage cost to wallet tenths via verified credits/USD."""
    cost_usd = kaya_usage_usd_cost(usage)
    credits = kaya_usd_to_credits(cost_usd)
    fx = kaya_credit_toman_rate()
    if credits is None or fx is None:
        return None
    actual_cost = Decimal(str(credits)) * fx
    return toman_to_wallet_tenths(apply_profit(actual_cost))


def wallet_settle(user_id, reserved_tenths, final_tenths, kind, description, hold_id=None):
    """Atomically settle one existing hold. Never re-charge a missing hold or create a negative balance."""
    reserved_tenths, final_tenths = int(reserved_tenths), int(final_tenths)
    if reserved_tenths < 0 or final_tenths < 0:
        return False, max(0, final_tenths)
    delta = final_tenths - reserved_tenths
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        if hold_id is not None:
            hold = c.execute("SELECT user_id,tenths FROM wallet_holds WHERE id=?", (int(hold_id),)).fetchone()
            if not hold or int(hold["user_id"]) != int(user_id) or int(hold["tenths"]) != reserved_tenths:
                return False, max(0, delta)
        if delta > 0:
            row = c.execute("SELECT balance_tenths FROM wallets WHERE user_id=?", (int(user_id),)).fetchone()
            available = int(row[0]) if row else 0
            if available < delta:
                return False, delta - available
        if hold_id is not None:
            if c.execute("DELETE FROM wallet_holds WHERE id=?", (int(hold_id),)).rowcount != 1:
                return False, max(0, delta)
        if delta > 0:
            c.execute("UPDATE wallets SET balance_tenths=balance_tenths-?,spent_tenths=spent_tenths+? WHERE user_id=?",
                      (delta, delta, int(user_id)))
        elif delta < 0:
            refund = -delta
            c.execute("UPDATE wallets SET balance_tenths=balance_tenths+?,spent_tenths=MAX(0,spent_tenths-?) WHERE user_id=?",
                      (refund, refund, int(user_id)))
        if delta:
            c.execute("INSERT INTO wallet_transactions(user_id,delta_tenths,kind,description,created_at) VALUES(?,?,?,?,?)",
                      (int(user_id), -delta, "settlement", str(description)[:500], now))
        if hold_id is not None:
            c.execute("""UPDATE billing_reconciliations SET status='resolved',final_tenths=?,resolved_at=?,
                detail=CASE WHEN COALESCE(detail,'')='' THEN 'settled' ELSE detail || '; settled' END
                WHERE hold_id=? AND status='pending'""",
                (final_tenths, now, int(hold_id)))
    return True, 0


def create_billing_reconciliation(user_id, kind, model, started_at, usage, hold_id,
                                  reserved_tenths, detail, *, response_id=None,
                                  before_total=None, after_total=None, final_tenths=None,
                                  actual_cost_toman=None, delivered=False):
    """Persist unknown/underfunded billing evidence; no estimated cost is written."""
    now = datetime.now(timezone.utc).isoformat()
    try:
        usage_json = json.dumps(usage if isinstance(usage, dict) else {}, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        usage_json = "{}"
    with db() as c:
        if hold_id is not None:
            c.execute("""INSERT OR IGNORE INTO billing_reconciliations
                (hold_id,user_id,kind,model,started_at,response_id,usage_json,before_total,after_total,
                 reserved_tenths,final_tenths,actual_cost_toman,delivered,status,detail,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
                (int(hold_id),int(user_id),str(kind),str(model),str(started_at or ""),str(response_id or ""),
                 usage_json,before_total,after_total,int(reserved_tenths),final_tenths,actual_cost_toman,
                 1 if delivered else 0,str(detail or "")[:1000],now))
            # A streaming reservation creates a pending row before the provider call.
            # Enrich that same row when usage/response metadata becomes available.
            c.execute("""UPDATE billing_reconciliations SET user_id=?,kind=?,model=?,started_at=?,response_id=?,
                usage_json=?,before_total=?,after_total=?,reserved_tenths=?,final_tenths=?,actual_cost_toman=?,
                delivered=?,detail=? WHERE hold_id=? AND status='pending'""",
                (int(user_id),str(kind),str(model),str(started_at or ""),str(response_id or ""),usage_json,
                 before_total,after_total,int(reserved_tenths),final_tenths,actual_cost_toman,
                 1 if delivered else 0,str(detail or "")[:1000],int(hold_id)))
        else:
            c.execute("""INSERT INTO billing_reconciliations
                (user_id,kind,model,started_at,response_id,usage_json,before_total,after_total,
                 reserved_tenths,final_tenths,actual_cost_toman,delivered,status,detail,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending',?,?)""",
                (int(user_id),str(kind),str(model),str(started_at or ""),str(response_id or ""),usage_json,
                 before_total,after_total,int(reserved_tenths),final_tenths,actual_cost_toman,
                 1 if delivered else 0,str(detail or "")[:1000],now))
        row = c.execute("SELECT id FROM billing_reconciliations WHERE hold_id=?", (hold_id,)).fetchone() if hold_id is not None else c.execute("SELECT last_insert_rowid()").fetchone()
    return int(row[0]) if row else 0


def wallet_can_settle(user_id, reserved_tenths, final_tenths):
    row = wallet_balance(int(user_id))
    available = int(row["balance_tenths"] or 0) if row else 0
    return int(final_tenths) <= int(reserved_tenths) + available


def wallet_image_reserve_tenths(model):
    """Reserve from an explicit per-image catalog cost or verified real usage sample only."""
    candidates = []
    canonical = KAYA_PRICING_IMAGE_ALIASES.get(str(model or "").strip(), str(model or "").strip())
    with db() as c:
        row = c.execute("SELECT unit_price_toman,unit_price_credits,source FROM kaya_image_model_rates WHERE model=?", (canonical,)).fetchone()
        if row:
            try:
                if row[0] is not None and float(row[0]) > 0 and "unpriced" not in str(row[2]).lower():
                    candidates.append(float(row[0]))
            except (TypeError, ValueError):
                pass
            try:
                fx = kaya_credit_toman_rate()
                if row[1] is not None and float(row[1]) > 0 and fx is not None:
                    candidates.append(float(Decimal(str(row[1])) * fx))
            except (TypeError, ValueError):
                pass
        cutoff = (datetime.now(timezone.utc)-timedelta(days=120)).isoformat()
        samples = c.execute("SELECT MAX(credits) FROM kaya_image_usage_samples WHERE model=? AND observed_at>=?", (canonical,cutoff)).fetchone()
        fx = kaya_credit_toman_rate()
        if samples and samples[0] is not None and float(samples[0]) > 0 and fx is not None:
            candidates.append(float(Decimal(str(samples[0])) * fx))
    if not candidates:
        raise RuntimeError(f"برای تصویر {canonical} هزینه معتبر هر تصویر پیدا نشد؛ درخواست ارسال نشد و هیچ مبلغی کسر نشد.")
    # The highest verified provider cost is used as the authorization ceiling.
    return toman_to_wallet_tenths(apply_profit(max(candidates)))


def wallet_text_reserve_tenths(model, messages, output_cap):
    """Conservative pre-authorization from live per-token rates; final debit is actual KayaAI cost."""
    rates = kaya_model_rates(model)
    if rates is None:
        raise RuntimeError(f"تعرفه زنده و معتبر مدل {model} موجود نیست؛ درخواست پولی اجرا نشد.")
    try:
        raw = json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        input_ceiling = len(raw) + 2048
    except Exception:
        input_ceiling = 8192
    provider_ceiling_toman = (input_ceiling * float(rates[0]) + int(output_cap) * float(rates[1])) / 1_000_000.0
    if not math.isfinite(provider_ceiling_toman) or provider_ceiling_toman <= 0:
        raise RuntimeError("سقف پیش‌پرداخت بر اساس تعرفه معتبر قابل محاسبه نیست؛ درخواست اجرا نشد.")
    return toman_to_wallet_tenths(apply_profit(provider_ceiling_toman))

BANK_DETAILS = os.getenv("BANK_DETAILS", "اطلاعات پرداخت هنوز توسط مدیر تنظیم نشده است.").strip()
PAYMENT_NOTE = os.getenv("PAYMENT_NOTE", "").strip()

AUTO_GATEWAY_ENABLED = os.getenv("AUTO_GATEWAY_ENABLED", "0").strip().lower() in ("1", "true", "yes")
AUTO_GATEWAY_PROVIDER = os.getenv("AUTO_GATEWAY_PROVIDER", "zarinpal").strip().lower()
ZARINPAL_MERCHANT_ID = os.getenv("ZARINPAL_MERCHANT_ID", "").strip()
ZARINPAL_SANDBOX = os.getenv("ZARINPAL_SANDBOX", "0").strip().lower() in ("1", "true", "yes")
GATEWAY_CALLBACK_URL = os.getenv("GATEWAY_CALLBACK_URL", "").strip()

def _zarinpal_endpoints():
    if ZARINPAL_SANDBOX:
        return (
            "https://sandbox.zarinpal.com/pg/v4/payment/request.json",
            "https://sandbox.zarinpal.com/pg/v4/payment/verify.json",
            "https://sandbox.zarinpal.com/pg/StartPay/",
        )
    return (
        "https://payment.zarinpal.com/pg/v4/payment/request.json",
        "https://payment.zarinpal.com/pg/v4/payment/verify.json",
        "https://payment.zarinpal.com/pg/StartPay/",
    )

def credit_gateway_payment(req_id: int, ref_id: str) -> bool:
    """Approve a subscription invoice once; customer wallet top-ups are disabled."""
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        req = c.execute(
            "SELECT user_id, COALESCE(plan,'') AS plan FROM payment_requests WHERE id=?",
            (req_id,),
        ).fetchone()
        if not req:
            return False
        raw_plan = str(req["plan"] or "").lower()
        plan = normalize_subscription_plan(raw_plan)
        if plan not in ("go", "plus", "pro"):
            return False
        cur = c.execute(
            "UPDATE payment_requests SET status='approved',reference=?,reviewed_at=? "
            "WHERE id=? AND status!='approved'",
            (f"ZP:{ref_id}", now, req_id),
        )
        if cur.rowcount != 1:
            return False
    credit_subscription_purchase(int(req["user_id"]), plan, req_id, now, wallet_tenths=0)
    return True

async def auto_verify_payments(app):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
    with db() as c:
        rows = c.execute(
            "SELECT id,user_id,tokens,amount_rial,reference,COALESCE(plan,'') AS plan FROM payment_requests "
            "WHERE COALESCE(plan,'') IN ('go','plus','pro') "
            "AND status IN ('awaiting_payment','awaiting_reference','review','expired','cancelled') "
            "AND COALESCE(reference,'')!='' AND reference NOT LIKE 'ZP:%' AND created_at>? "
            "ORDER BY RANDOM() LIMIT 30", (cutoff,)).fetchall()
    for r in rows:
        ok, ref_id, _ = await gateway_verify_payment(r["id"], r["reference"], int(r["amount_rial"]))
        if not ok or not credit_gateway_payment(r["id"], ref_id):
            continue
        approved_plan = normalize_subscription_plan(str(r["plan"] or ""))
        if approved_plan not in ("go", "plus", "pro"):
            continue
        try:
            note = (
                f"اشتراک {approved_plan.upper()} به مدت ۳۰ روز فعال شد؛ مصرف از سهمیه روزانه انجام می‌شود."
                if get_user_lang(int(r["user_id"])) != "en"
                else f"{approved_plan.upper()} is active for 30 days; usage is included in rolling usage credits."
            )
            await app.bot.send_message(chat_id=r["user_id"], text=note)
        except Exception:
            logging.getLogger("drn").warning("could not notify user about invoice %s", r["id"])

async def auto_verify_loop(app):
    while True:
        await asyncio.sleep(60)
        try:
            await auto_verify_payments(app)
        except Exception:
            logging.getLogger("drn").exception("auto payment verification failed")

async def gateway_create_payment(req_id: int, amount_rial: int, description: str):
    """Create an automatic payment link via Zarinpal (when configured)."""
    if not AUTO_GATEWAY_ENABLED:
        return None, "درگاه خودکار غیرفعال است."
    if AUTO_GATEWAY_PROVIDER != "zarinpal" or not ZARINPAL_MERCHANT_ID:
        return None, "تنظیمات درگاه زرین‌پال (ZARINPAL_MERCHANT_ID) کامل نیست."
    req_url, _, start_base = _zarinpal_endpoints()
    payload = {
        "merchant_id": ZARINPAL_MERCHANT_ID,
        "amount": int(amount_rial),
        "description": description[:250],
        "metadata": {"order_id": str(req_id)},
    }
    if GATEWAY_CALLBACK_URL:
        sep = "&" if "?" in GATEWAY_CALLBACK_URL else "?"
        payload["callback_url"] = f"{GATEWAY_CALLBACK_URL}{sep}req_id={req_id}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(req_url, json=payload)
        data = r.json() if r.content else {}
        d = (data.get("data") or {}) if isinstance(data, dict) else {}
        if r.status_code == 200 and int(d.get("code", 0)) == 100 and d.get("authority"):
            authority = str(d["authority"])
            try:
                with db() as c:
                    c.execute("UPDATE payment_requests SET reference=? WHERE id=?", (authority, req_id))
            except sqlite3.OperationalError:
                pass
            return f"{start_base}{authority}", ""
        err = (data.get("errors") or data.get("message") or f"HTTP {r.status_code}")
        return None, str(err)[:300]
    except Exception as exc:
        return None, str(exc)[:300]

async def gateway_verify_payment(req_id: int, authority: str, amount_rial: int):
    """Verify an authority with Zarinpal v4 API."""
    if not ZARINPAL_MERCHANT_ID or not authority:
        return False, "", "شناسه پیگیری یا مرچنت درگاه موجود نیست."
    _, ver_url, _ = _zarinpal_endpoints()
    payload = {
        "merchant_id": ZARINPAL_MERCHANT_ID,
        "amount": int(amount_rial),
        "authority": authority.strip(),
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(ver_url, json=payload)
        data = r.json() if r.content else {}
        d = (data.get("data") or {}) if isinstance(data, dict) else {}
        code = int(d.get("code", 0))
        if r.status_code == 200 and code in (100, 101):
            return True, str(d.get("ref_id") or authority), ""
        return False, "", str(data.get("errors") or code)[:300]
    except Exception as exc:
        return False, "", str(exc)[:300]


PROVIDERS = {
    "inferway": {
        "label": "Inferway",
        "base": "https://api.inferway.ai/v1",
        "key": INFERWAY_API_KEY,
        "model": os.getenv("INFERWAY_MODEL", "deepseek/deepseek-v4.1-flash-1017"),
    },
    "horde": {
        "label": "AI Horde",
        "base": "https://oai.aihorde.net/v1",
        "key": HORDE_API_KEY,
        "model": os.getenv("HORDE_CHAT_MODEL", "koboldcpp/any"),
    },
    "apillmfree": {
        "label": "API LLM Free",
        "base": "https://api.apillmfree.com/v1",
        "key": APILLMFREE_API_KEY,
        "model": os.getenv("APILLMFREE_MODEL", "free-ai"),
    },
    "kitani": {
        "label": "Kitani",
        "base": "https://api.kitani.ai/v1",
        "key": KITANI_API_KEY,
        "model": os.getenv("KITANI_MODEL", "auto"),
    },
    "kaya": {
        "label": "KayaAI",
        "base": (lambda value: value if value.endswith("/v1") else value + "/v1")(
            os.getenv("KAYA_API_BASE_URL", "https://kayaai.ir/api").rstrip("/")
        ),
        "key": KAYA_API_KEY,
        "model": os.getenv("KAYA_MODEL", "deepseek/deepseek-v4.1-flash-1017"),
    },
}
# Migrate the obsolete v2 placeholder automatically; it is not a valid Inferway model.
if PROVIDERS["inferway"]["model"] == "openai/gpt-4o-mini":
    PROVIDERS["inferway"]["model"] = "deepseek/deepseek-v4.1-flash-1017"

# In-memory conversation state. Usage records are persisted in SQLite.
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.Error:
        pass
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, user_id INTEGER, provider TEXT NOT NULL,
            model TEXT, kind TEXT NOT NULL, prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0, total_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL, status TEXT NOT NULL, detail TEXT,
            actual_cost_credits REAL, actual_cost_toman REAL, cost_source TEXT, provider_request_id TEXT
        )""")
        usage_cols = {r[1] for r in c.execute("PRAGMA table_info(usage)").fetchall()}
        for col, definition in (
            ("actual_cost_credits", "REAL"), ("actual_cost_toman", "REAL"),
            ("cost_source", "TEXT"), ("provider_request_id", "TEXT"),
        ):
            if col not in usage_cols:
                c.execute(f"ALTER TABLE usage ADD COLUMN {col} {definition}")
        c.execute("""CREATE TABLE IF NOT EXISTS settings (
            user_id INTEGER PRIMARY KEY, provider TEXT NOT NULL DEFAULT 'inferway'
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS user_models (
            user_id INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
            PRIMARY KEY(user_id, provider)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS image_settings (
            user_id INTEGER PRIMARY KEY, provider TEXT NOT NULL DEFAULT 'horde', model TEXT NOT NULL DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS horde_jobs (
            job_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            model TEXT, prompt TEXT, created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending'
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS quota_snapshots (
            provider TEXT PRIMARY KEY, remaining_requests TEXT, remaining_tokens TEXT,
            captured_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS wallets (
            user_id INTEGER PRIMARY KEY, balance_tenths INTEGER NOT NULL DEFAULT 0,
            purchased_tenths INTEGER NOT NULL DEFAULT 0, spent_tenths INTEGER NOT NULL DEFAULT 0,
            text_messages INTEGER NOT NULL DEFAULT 0, image_count INTEGER NOT NULL DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS wallet_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            delta_tenths INTEGER NOT NULL, kind TEXT NOT NULL, description TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS free_usage (
            user_id INTEGER NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day, kind)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_billed_ids (
            site_id TEXT PRIMARY KEY, user_id INTEGER, credits REAL, model TEXT, created_at TEXT NOT NULL
        )""")
        # Shared with the Telegram bot: serialize KayaAI billing probes across processes.
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_model_locks (
            model TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS payment_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            tokens INTEGER NOT NULL, amount_rial INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'awaiting_payment', reference TEXT DEFAULT '',
            created_at TEXT NOT NULL, reviewed_at TEXT DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS paid_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
            model TEXT NOT NULL, source TEXT NOT NULL,
            provider_cost_toman REAL NOT NULL DEFAULT 0,
            sale_tenths INTEGER NOT NULL DEFAULT 0,
            profit_tenths INTEGER NOT NULL DEFAULT 0,
            detail TEXT DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS refund_keys (
            refund_key TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            tenths INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_payment_status_created ON payment_requests(status, created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_usage_user_ts ON usage(user_id, ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_wallet_tx_user ON wallet_transactions(user_id, id)")
        c.execute("""CREATE TABLE IF NOT EXISTS billing_reconciliations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hold_id INTEGER,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            model TEXT NOT NULL,
            started_at TEXT,
            response_id TEXT,
            usage_json TEXT NOT NULL DEFAULT '{}',
            before_total REAL,
            after_total REAL,
            reserved_tenths INTEGER NOT NULL DEFAULT 0,
            final_tenths INTEGER,
            actual_cost_toman REAL,
            delivered INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            detail TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            resolved_at TEXT
        )""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_billing_reconcile_hold ON billing_reconciliations(hold_id) WHERE hold_id IS NOT NULL")
        c.execute("CREATE INDEX IF NOT EXISTS idx_billing_reconcile_status ON billing_reconciliations(status, created_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            tokens INTEGER NOT NULL,
            max_uses INTEGER NOT NULL DEFAULT 100,
            used_count INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS promo_redemptions (
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            redeemed_at TEXT NOT NULL,
            PRIMARY KEY (code, user_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS referrals (
            referred_user_id INTEGER PRIMARY KEY,
            referrer_user_id INTEGER NOT NULL,
            rewarded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_pair_codes (
            code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL, last_used_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_chat_user_id ON app_chat_messages(user_id, id)")
        c.execute("""CREATE TABLE IF NOT EXISTS vip_daily_usage (
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            tenths INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_model_rates (
            model TEXT PRIMARY KEY, input_toman_m REAL NOT NULL, output_toman_m REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'catalog', synced_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_image_model_rates (
            model TEXT PRIMARY KEY, unit_price_toman REAL, unit_price_credits REAL,
            source TEXT NOT NULL DEFAULT 'catalog', raw_card_text TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_image_usage_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sample_key TEXT UNIQUE,
            model TEXT NOT NULL, cost_usd REAL NOT NULL, credits REAL NOT NULL,
            source TEXT NOT NULL, observed_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_kaya_image_usage_samples_model_time ON kaya_image_usage_samples(model, observed_at)")
        for sample_model, sample in KAYA_VERIFIED_IMAGE_COST_SAMPLES.items():
            c.execute(
                "INSERT OR IGNORE INTO kaya_image_usage_samples(sample_key,model,cost_usd,credits,source,observed_at) VALUES(?,?,?,?,?,?)",
                (sample["sample_key"], sample_model, sample["cost_usd"], sample["credits"],
                 "controlled_probe_inline_usd_plus_account_delta", sample["observed_at"]),
            )
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_price_sync (
            id INTEGER PRIMARY KEY CHECK(id=1), synced_at TEXT, model_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'never', detail TEXT DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS kaya_credit_fx (
            id INTEGER PRIMARY KEY CHECK(id=1), toman_per_credit REAL NOT NULL,
            synced_at TEXT NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'kayaai_pricing'
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS paid_feature_settings (
            user_id INTEGER NOT NULL, feature TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            PRIMARY KEY(user_id, feature)
        )""")
        # Remove persisted state for the retired feature flag.
        c.execute("DELETE FROM paid_feature_settings WHERE feature='research'")
        c.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL CHECK(plan IN ('free','go','plus','pro')),
            starts_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            nsfw_enabled INTEGER NOT NULL DEFAULT 1,
            nsfw_text_locked INTEGER NOT NULL DEFAULT 1,
            nsfw_image_locked INTEGER NOT NULL DEFAULT 1,
            web_search_enabled INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS subscription_daily_usage (
            user_id INTEGER NOT NULL, day TEXT NOT NULL,
            text_count INTEGER NOT NULL DEFAULT 0, image_count INTEGER NOT NULL DEFAULT 0,
            image_analysis_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, day)
        )""")
        daily_cols = {r[1] for r in c.execute("PRAGMA table_info(subscription_daily_usage)").fetchall()}
        if "image_analysis_count" not in daily_cols:
            c.execute("ALTER TABLE subscription_daily_usage ADD COLUMN image_analysis_count INTEGER NOT NULL DEFAULT 0")
        # Upgrade legacy subscription schemas to the supported four-tier catalog.
        sub_sql = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='subscriptions'").fetchone()
        sub_schema_sql = str(sub_sql[0]).lower() if sub_sql else ""
        if sub_sql and "'go'" not in sub_schema_sql:
            c.execute("ALTER TABLE subscriptions RENAME TO subscriptions_v417_migration")
            c.execute("""CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL CHECK(plan IN ('free','go','plus','pro')),
                starts_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                nsfw_enabled INTEGER NOT NULL DEFAULT 1,
                nsfw_text_locked INTEGER NOT NULL DEFAULT 1,
                nsfw_image_locked INTEGER NOT NULL DEFAULT 1,
                web_search_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )""")
            old_cols = {r[1] for r in c.execute("PRAGMA table_info(subscriptions_v417_migration)").fetchall()}
            text_lock = "nsfw_text_locked" if "nsfw_text_locked" in old_cols else "nsfw_enabled"
            image_lock = "nsfw_image_locked" if "nsfw_image_locked" in old_cols else "nsfw_enabled"
            web_lock = "web_search_enabled" if "web_search_enabled" in old_cols else "0"
            c.execute(f"INSERT INTO subscriptions(user_id,plan,starts_at,expires_at,nsfw_enabled,nsfw_text_locked,nsfw_image_locked,web_search_enabled,updated_at) SELECT user_id,CASE WHEN lower(plan)='max' THEN 'free' WHEN lower(plan) IN ('go','plus','pro') THEN lower(plan) ELSE 'free' END,starts_at,expires_at,nsfw_enabled,{text_lock},{image_lock},{web_lock},updated_at FROM subscriptions_v417_migration")
            c.execute("DROP TABLE subscriptions_v417_migration")
        # Split the former shared NSFW preference into independent text/image locks.
        # Existing users retain their previous setting in both new controls.
        sub_cols = {r[1] for r in c.execute("PRAGMA table_info(subscriptions)").fetchall()}
        if "nsfw_text_locked" not in sub_cols:
            c.execute("ALTER TABLE subscriptions ADD COLUMN nsfw_text_locked INTEGER NOT NULL DEFAULT 1")
            c.execute("UPDATE subscriptions SET nsfw_text_locked=nsfw_enabled")
        if "nsfw_image_locked" not in sub_cols:
            c.execute("ALTER TABLE subscriptions ADD COLUMN nsfw_image_locked INTEGER NOT NULL DEFAULT 1")
            c.execute("UPDATE subscriptions SET nsfw_image_locked=nsfw_enabled")
        if "web_search_enabled" not in sub_cols:
            c.execute("ALTER TABLE subscriptions ADD COLUMN web_search_enabled INTEGER NOT NULL DEFAULT 0")
        # Preserve old payment/wallet history; store the exact fractional token grant per subscription invoice.
        c.execute("CREATE TABLE IF NOT EXISTS subscription_grants (payment_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, plan TEXT NOT NULL, wallet_tenths INTEGER NOT NULL, created_at TEXT NOT NULL)")
        # Preserve old payment/wallet history, but mark subscription invoices separately.
        cols = {r[1] for r in c.execute("PRAGMA table_info(payment_requests)").fetchall()}
        if 'plan' not in cols:
            c.execute("ALTER TABLE payment_requests ADD COLUMN plan TEXT NOT NULL DEFAULT ''")
        if 'wallet_tenths' not in cols:
            c.execute("ALTER TABLE payment_requests ADD COLUMN wallet_tenths INTEGER NOT NULL DEFAULT 0")


def init_lang_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS user_lang (
            user_id INTEGER PRIMARY KEY,
            lang TEXT NOT NULL DEFAULT 'fa'
        )""")

def get_user_lang(user_id: int, context=None) -> str:
    if context is not None and "lang" in context.user_data:
        val = context.user_data["lang"]
        if val in ("fa", "en"):
            return val
    try:
        with db() as c:
            r = c.execute("SELECT lang FROM user_lang WHERE user_id=?", (user_id,)).fetchone()
        if r and r[0] in ("fa", "en"):
            if context is not None:
                context.user_data["lang"] = r[0]
            return r[0]
    except Exception:
        pass
    return "fa"

def set_user_lang(user_id: int, lang: str, context=None):
    lang = "en" if lang == "en" else "fa"
    if context is not None:
        context.user_data["lang"] = lang
    with db() as c:
        c.execute(
            "INSERT INTO user_lang(user_id, lang) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang",
            (user_id, lang),
        )

def lang_picker_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("فارسی 🇮🇷", callback_data="lang:fa"),
            InlineKeyboardButton("🇬🇧 English", callback_data="lang:en"),
        ]
    ])

def tr(lang: str, fa: str, en: str) -> str:
    return en if lang == "en" else fa

def loc(lang: str, fa: str, en: str) -> str:
    return en if lang == "en" else fa

def ui_lang(user_id, context=None) -> str:
    return get_user_lang(user_id, context)

def b(lang: str, fa: str, en: str) -> str:
    return en if lang == "en" else fa


L10N = {
    "fa": {
        "lang_pick_title": "زبان 🇮🇷 ربات را انتخاب کن / 🇬🇧 Choose bot language:\n\nCurrent: <b>🇮🇷 فارسی</b>",
        "lang_chosen_toast": "فارسی 🇮🇷 انتخاب شد",
        "home_title": "<b>منوی 🏠 اصلی</b>\n\nبخش موردنظرت را انتخاب کن:",
        "text_title": "<b>گفت‌وگوی 💬 متنی</b>\n\nابتدا نوع مدل را انتخاب کن:",
        "tier_free": "رایگان 🆓",
        "tier_paid": "اشتراکی 👑",
        "tier_paid_locked": "🔒 نیاز به اشتراک Go / Plus / Pro",
        "main_menu_btn": "منوی 🏠 اصلی",
        "back_btn": "↩️ بازگشت",
        "ws_on": "وب 🪩🌐 سرچ · 🟢 فعال",
        "ws_off": "وب 🪩🌐 سرچ · 🔴 خاموش",
        "ws_toast_on": "وب 🟢 سرچ فعال شد",
        "ws_toast_off": "وب 🔴 سرچ خاموش شد",
        "image_title": "<b>استودیو 🖼 تصویر</b>\n\nبخش فعال: <b>{provider_label}</b>\nمدل انتخاب‌شده: <code>{model}</code>\n\nبخش رایگان یا VIP را انتخاب کن:",
        "provider_paid": "پولی",
        "provider_free": "رایگان",
        "img_free_btn": "تولید 🆓 تصویر رایگان",
        "img_paid_unlocked_btn": "استودیو 💎 تصویر VIP",
        "img_paid_locked_btn": "تصویر 🔒 نیاز به اشتراک Plus / Pro",
        "img_fetching_free": "در 🆓 حال دریافت مدل‌های برتر رایگان تصویر...",
        "img_free_header": "<b>مدل‌های 🆓 رایگان تصویر</b>",
        "img_free_sub": "فهرست زنده · {count} مدل برتر",
        "img_free_note": "مدل‌ها رایگان و جامعه‌محورند؛ سرعت و زمان انتظار به داوطلبان فعال و صف بستگی دارد.",
        "img_pick_prompt": "برای انتخاب، دکمه مدل موردنظر را بزن:",
        "img_paid_header": "<b>مدل‌های 💳 پولی تصویر</b>",
        "img_paid_sub": "برای هر مدل توضیح کوتاه درج شده است:",
        "img_paid_pick": "مدل موردنظر را انتخاب کن:",
        "img_paid_picked": "مدل ✅ تصویر پولی انتخاب شد: {label}\nشناسه: {model_id}\n\nحالا توضیح تصویر را بفرست.",
        "text_fetching_free": "در 🆓 حال بررسی مدل‌های منتخب رایگان...",
        "text_free_header": "<b>مدل‌های 🆓 رایگان متن</b>",
        "text_free_sub": "فقط مدل‌های منتخب نمایش داده می‌شوند. برای هر مدل، توضیح کوتاه و سهمیه اعلامی آمده است:",
        "text_free_warn": "برخی ⚠️ سرویس‌ها فعلاً پاسخ ندادند؛ مدل‌های در دسترس نمایش داده شده‌اند.",
        "text_paid_header": "<b>مدل‌های 💳 پولی گفت‌وگوی متنی</b>",
        "text_paid_pick": "مدل موردنظرت را انتخاب کن:",
        "text_model_picked": "مدل ✅ انتخاب شد:\n{label}\n\nحالا پیام خود را بفرست.",
        "kaya_model_picked": "مدل ✅ انتخاب شد: {label}\n{hint}\n\nحالا پیام خود را بفرست.",
        "wallet_buy_btn": "مشاهده 👑 اشتراک",
        "wallet_go_btn": "رفتن به اشتراک 👑 VIP",
        "locked_title": "<b>دسترسی 🔒 VIP به {kind_label} قفل است</b>",
        "locked_body": "برای استفاده از مدل‌های پولی، اشتراک Go، Plus یا Pro را فعال کن.",
        "locked_toast_text": "بخش متن پولی 🔒 است؛ اشتراک Go، Plus یا Pro را فعال کن.",
        "locked_toast_img": "بخش تصویر 🔒 است؛ اشتراک Go، Plus یا Pro را فعال کن.",
        "wallet_title": "<b>اشتراک و سهمیه مصرف Drn AI</b>",
        "wallet_bal": "مصرف بر اساس سهمیه روزانه اشتراک است.",
        "wallet_purchased": "سوابق خرید تاریخی در دفتر مالی نگهداری می‌شوند.",
        "wallet_spent": "سوابق مصرف تاریخی در دفتر مالی نگهداری می‌شوند.",
        "wallet_stats": "آمار مصرف اشتراک",
        "wallet_no_tx": "تراکنش اشتراکی ثبت نشده است.",
        "wallet_recent_tx": "<b>۵ پرداخت اشتراک اخیر</b>",
        "wallet_rate": "قیمت‌گذاری بر اساس پلن اشتراک است.",
        "wallet_refresh": "به‌روزرسانی 🔄 وضعیت اشتراک",
        "wallet_promo_btn": "کدهای شارژ غیرفعال‌اند",
        "wallet_ref_btn": "پاداش ارجاع غیرفعال است",
        "wallet_promo_prompt": "کدهای شارژ کیف پول غیرفعال‌اند.",
        "wallet_ref_text": "سیستم معرفی دوستان و پاداش کیف پول غیرفعال است.",
        "back_to_wallet": "↩️ بازگشت به اشتراک",
        "invoice_submitted": "پرداخت فاکتور اشتراک #{req_id} ثبت شد. پس از بررسی، پلن فعال می‌شود و مصرف از سهمیه روزانه خواهد بود.",
        "invoice_cancelled": "فاکتور 🗑 شماره #{req_id} لغو شد.",
        "buy_new_pack": "مشاهده پلن‌های اشتراک",
        "invoice_title": "<b>فاکتور 🧾 اشتراک #{req_id}</b>\n\nپلن: <b>{plan}</b>\nمبلغ قابل پرداخت: <b>{amount:,} ریال</b>\n\n💳 اطلاعات پرداخت:\n<code>{bank}</code>\n\nپس از پرداخت، دکمه «پرداخت را انجام دادم» را بزن.",
        "pay_approved_user": "پرداخت اشتراک تأیید شد؛ پلن شما فعال است و مصرف از سهمیه روزانه انجام می‌شود.",
        "pay_rejected_user": "درخواست ❌ پرداخت شماره #{req_id} تأیید نشد. برای پیگیری با پشتیبانی تماس بگیر.",
        "pay_ref_bonus_admin": "پاداش‌های ارجاع مبتنی بر کیف پول غیرفعال‌اند.",
        "terms_title": "<b>قوانین، 📜 شفافیت مالی و حریم خصوصی Drn AI</b>",
        "reset_done": "گفت‌وگو ریست شد ✅\nپیام‌های قبلی پاک شدند و مدل دیگر آن‌ها را به یاد ندارد.",
        "choose_start": "ابتدا از /start بخش متن یا تصویر را انتخاب کن.",
        "busy_msg": "⏳ درخواست قبلی‌ات هنوز در حال انجام است؛ لطفاً تا رسیدن جواب صبر کن.",
        "preparing_reply": "⏳ در حال آماده‌سازی پاسخ از مدل {model}{ws}...",
        "ws_active": " · 🌐 وب فعال",
        "cost_msg_footer": "\n\nمصرف این پیام از سهمیه روزانه اشتراک انجام شد.",
        "cost_img_footer": "مصرف این تصویر از سهمیه روزانه اشتراک انجام شد.",
        "web_sources": "\n\n🌐 <b>منابع جست‌وجوی وب:</b>",
        "img_done_caption": "تصویر ✅ تولید شد\nمدل: {model}",
        "img_wait_paid": "⏳ درخواست تصویر ارسال شد؛ لطفاً صبر کن...",
        "img_wait_free": "⏳ درخواست تصویر رایگان ثبت شد؛ در حال انتظار برای صف...",
        "img_err_refund": "خطا ⚠️ در تولید تصویر؛ سهمیه مصرف نشد:\n{err}",
        "img_free_cooldown": "⏱ تولید تصویر رایگان هر {cd} ثانیه یک بار ممکن است؛ {left} ثانیه دیگر دوباره تلاش کن.",
        "txt_free_cooldown": "⏱ برای جلوگیری از فشار روی سرویس رایگان، {left} ثانیه دیگر پیام بعدی را بفرست.",
        "img_free_limit": "سهمیه 📅 رایگان تصویر امروزت ({lim} تصویر) تمام شد و فردا ساعت ۰۰:۰۰ به وقت تهران تازه می‌شود.\nبرای ادامه می‌توانی از مدل‌های پولی تصویر استفاده کنی.",
        "txt_free_limit": "سهمیه 📅 رایگان امروزت ({lim} پیام) تمام شد و فردا ساعت ۰۰:۰۰ به وقت تهران تازه می‌شود.\nبرای ادامه می‌توانی از مدل‌های پولی استفاده کنی.",
        "insufficient_bal": "برای استفاده از مدل‌های پولی، اشتراک Go، Plus یا Pro لازم است.",
        "err_prefix": "خطا ⚠️:\n{msg}",
        "no_answer": "پاسخی دریافت نشد؛ لطفاً دوباره تلاش کن.",
        "admin_pw_prompt": "رمز 🔐 عبور پنل مدیریت را ارسال کن:",
        "admin_denied": "دسترسی ⛔ غیرمجاز.",
        "admin_pw_wrong": "رمز ❌ عبور اشتباه است ({count}/5).",
        "admin_pw_locked": "رمز ⛔ اشتباه بود؛ ورود مدیریت به مدت ۵ دقیقه قفل شد.",
        "admin_title": "پنل 🔐 مدیریت ربات (v{ver})",
        "admin_refresh": "تازه‌سازی 🔄 آمار",
        "admin_payments": "پرداخت‌ها 💳",
        "admin_profit": "گزارش 📊 سود",
        "admin_reconcile": "حسابرسی 🧮",
        "admin_ledger": "دفتر 📒 پولی",
        "admin_backup": "بک‌آپ 💾 فوری",
        "admin_help_btn": "راهنمای 📖 کامل دستورات مدیریت",
        "admin_ws_btn": "وب 🌐 VIP",
        "back_to_img": "↩️ بازگشت به استودیو تصویر",
        "back_to_free_txt": "↩️ بازگشت به فهرست مدل‌های رایگان متن",
        "img_paid_alert": "هشدار ⚠️ هزینه تصویر\n\nمحاسبه بر اساس مصرف واقعی تصویر است و نرخ ثابت برای هر تصویر وجود ندارد.",
        "text_paid_alert": "هشدار ⚠️ هزینه متن\n\nمحاسبه بر اساس مصرف واقعی توکن ورودی و خروجی متن است و نرخ ثابت برای هر پیام وجود ندارد.",
    },
    "en": {
        "lang_pick_title": "زبان 🇮🇷 ربات را انتخاب کن / 🇬🇧 Choose bot language:\n\nCurrent: <b>🇬🇧 English</b>",
        "lang_chosen_toast": "🇬🇧 English selected",
        "home_title": "🏠 <b>Main Menu</b>\n\nChoose a section:",
        "text_title": "💬 <b>Text Chat</b>\n\nChoose a model tier first:",
        "tier_free": "🆓 Free",
        "tier_paid": "👑 Subscription",
        "tier_paid_locked": "🔒 VIP Paid · Buy Tokens",
        "main_menu_btn": "🏠 Main Menu",
        "back_btn": "↩️ Back",
        "ws_on": "🪩🌐 Web Search · 🟢 ON",
        "ws_off": "🪩🌐 Web Search · 🔴 OFF",
        "ws_toast_on": "🟢 Web search enabled",
        "ws_toast_off": "🔴 Web search disabled",
        "image_title": "🖼 <b>Image Studio</b>\n\nActive tier: <b>{provider_label}</b>\nSelected model: <code>{model}</code>\n\nChoose Free or VIP:",
        "provider_paid": "Paid VIP",
        "provider_free": "Free",
        "img_free_btn": "🆓 Free Image Generation",
        "img_paid_unlocked_btn": "💎 VIP Image Studio",
        "img_paid_locked_btn": "🔒 VIP Image · Buy Tokens",
        "img_fetching_free": "🆓 Fetching top free image models...",
        "img_free_header": "🆓 <b>Free Image Models</b>",
        "img_free_sub": "Live catalog · Top {count} models",
        "img_free_note": "Community-hosted free models; speed and queue times depend on active workers.",
        "img_pick_prompt": "Tap a model button below to select it:",
        "img_paid_header": "💳 <b>Paid VIP Image Models</b>",
        "img_paid_sub": "Short notes for each model:",
        "img_paid_pick": "Choose a model:",
        "img_paid_picked": "✅ Paid image model selected: {label}\nID: {model_id}\n\nSend your image prompt now.",
        "text_fetching_free": "🆓 Checking curated free text models...",
        "text_free_header": "🆓 <b>Free Text Models</b>",
        "text_free_sub": "Curated models only, with short descriptions and published quotas:",
        "text_free_warn": "⚠️ Some providers did not respond; available models are shown.",
        "text_paid_header": "💳 <b>Paid VIP Text Models</b>",
        "text_paid_pick": "Choose a model:",
        "text_model_picked": "✅ Model selected:\n{label}\n\nSend your message now.",
        "kaya_model_picked": "✅ Model selected: {label}\n{hint}\n\nSend your message now.",
        "wallet_buy_btn": "👑 View Subscription",
        "wallet_go_btn": "👑 Open Subscription",
        "locked_title": "🔒 <b>VIP access to {kind_label} is locked</b>",
        "locked_body": "Activate a Go, Plus, or Pro monthly subscription to unlock paid models.",
        "locked_toast_text": "🔒 Paid text requires a Go, Plus, or Pro subscription.",
        "locked_toast_img": "🔒 Paid images require a Go, Plus, or Pro subscription.",
        "wallet_title": "<b>Drn AI subscriptions & rolling usage credits</b>",
        "wallet_bal": "Usage is included in daily subscription quotas.",
        "wallet_purchased": "Historical purchase records are retained in the financial ledger.",
        "wallet_spent": "Historical usage records are retained in the financial ledger.",
        "wallet_stats": "Subscription usage statistics",
        "wallet_no_tx": "No subscription payment history yet.",
        "wallet_recent_tx": "<b>Last 5 subscription payments</b>",
        "wallet_rate": "Pricing is based on the selected subscription tier.",
        "wallet_refresh": "🔄 Refresh Subscription",
        "wallet_promo_btn": "Wallet promo codes disabled",
        "wallet_ref_btn": "Referral rewards disabled",
        "wallet_promo_prompt": "Wallet promo codes are disabled.",
        "wallet_ref_text": "Referral rewards and wallet credits are disabled.",
        "terms_title": "📜 <b>Drn AI Terms, Pricing & Privacy</b>",
        "reset_done": "✅ Chat reset.\nPrevious messages were erased and the model no longer remembers them.",
        "choose_start": "Use /start to pick Text Chat or Image Studio first.",
        "busy_msg": "⏳ Your previous request is still running; please wait.",
        "preparing_reply": "⏳ Preparing response from {model}{ws}...",
        "ws_active": " · 🌐 Web ON",
        "cost_msg_footer": "\n\nMessage usage is included in your daily subscription quota.",
        "cost_img_footer": "Image usage is included in your daily subscription quota.",
        "web_sources": "\n\n🌐 <b>Web Search Sources:</b>",
        "img_done_caption": "✅ Image generated\nModel: {model}",
        "img_wait_paid": "⏳ Image request sent; please wait...",
        "img_wait_free": "⏳ Free image request queued; waiting for worker...",
        "img_err_refund": "⚠️ Image error; reserved balance refunded:\n{err}",
        "img_free_cooldown": "⏱ Free image generation has a {cd}s cooldown; try again in {left}s.",
        "txt_free_cooldown": "⏱ Free text cooldown: wait {left}s before sending another message.",
        "img_free_limit": "📅 Daily free image limit ({lim}) reached; resets at 00:00 Tehran time.\nYou can use VIP image models.",
        "txt_free_limit": "📅 Daily free text limit ({lim}) reached; resets at 00:00 Tehran time.\nYou can use VIP text models.",
        "insufficient_bal": "A Go, Plus, or Pro subscription is required for paid models.",
        "err_prefix": "⚠️ Error:\n{msg}",
        "no_answer": "No response received; please try again.",
        "admin_pw_prompt": "🔐 Send the admin panel password:",
        "admin_denied": "⛔ Access denied.",
        "admin_pw_wrong": "❌ Invalid password ({count}/5).",
        "admin_pw_locked": "⛔ Too many failed attempts; admin login locked for 5 minutes.",
        "admin_title": "🔐 Admin Panel (v{ver})",
        "admin_refresh": "🔄 Refresh Stats",
        "admin_payments": "💳 Payments",
        "admin_profit": "📊 Profit Report",
        "admin_reconcile": "🧮 Reconcile",
        "admin_ledger": "📒 Ledger",
        "admin_backup": "💾 Backup Now",
        "admin_help_btn": "📖 Admin Commands Guide",
        "admin_ws_btn": "🌐 VIP Web",
        "img_paid_alert": "⚠️ Image Cost Notice\n\nBilling is based on actual image usage; there is no fixed price per image.",
        "text_paid_alert": "⚠️ Text Cost Notice\n\nBilling is based on actual input and output text token usage; there is no fixed price per message.",
        "img_fetch_err": "⚠️ Failed to fetch top 7 free image models.\n\nDetails: {detail}",
        "img_no_model": "Select a paid model from the Image Studio menu first.",
        "img_pick_paid_btn": "Select Paid Model",
        "img_min_bal": "⛔ This image model requires an eligible paid subscription. Upgrade your plan to continue.",
        "img_reserve_msg": "⏳ Image request sent; please wait...",
        "img_no_cost_info": "ℹ️ Image usage is included in your daily subscription quota.",
        "img_free_no_url": "Image output received, but URL format is unrecognized.",
        "img_free_pending": "⏳ Image is still queued or processing.\nDo not resend; use /jobs to check.\nID: {job_id}",
        "img_free_failed": "⚠️ Image generation did not complete.\n{err}\nID: {job_id}",
        "img_free_err": "⚠️ Image request error:\n{err}",
        "txt_no_rate": "⛔ No valid rate configured for this model; request cancelled.",
        "txt_min_bal": "⛔ This model requires a paid subscription. Upgrade to Go, Plus or Pro.",
        "vip_daily_cap": "⛔ Daily VIP limit ({lim} tokens) reached. Remaining today: {rem:.1f} tokens.",
        "txt_trunc_notice": "\n\n✂️ Response hit length limit; reply \"continue\" to resume.",
        "txt_trunc_wallet": " (Upgrade your subscription for a higher response limit.)",
        "txt_free_last": "\n\n🎁 That was your last free message today.",
        "txt_free_rem": "\n\n🎁 {rem} free messages left today.",
        "jobs_none": "No pending or queued image jobs found.",
        "jobs_checking": "Checking {count} image jobs...",
        "jobs_pending": "⏳ {job_id}\n{suffix}",
        "jobs_failed": "⚠️ Image job failed.\nID: {job_id}\nReason: {detail}",
        "jobs_done_cap": "✅ Image ready | Job: {job_id}",
        "jobs_unknown_fmt": "Result {job_id} is ready, but image format is unrecognized.",
        "jobs_err": "Checking {job_id} failed: {err}",
        "invoice_title": "🧾 <b>Subscription invoice #{req_id}</b>\n\nPlan: <b>{plan}</b>\nAmount due: <b>{amount:,} Rial</b>\n\n💳 Payment details:\n<code>{bank}</code>\n\nAfter paying, tap \"I Have Paid\".",
        "paid_btn": "✅ I Have Paid",
        "cancel_invoice_btn": "🗑 Cancel Invoice",
        "back_to_wallet": "↩️ Back to subscriptions",
        "invoice_submitted": "✅ Subscription invoice #{req_id} submitted. Your plan will activate after review; usage is included in rolling usage credits.",
        "invoice_cancelled": "🗑 Invoice #{req_id} cancelled.",
        "buy_new_pack": "View subscription plans",
        "pay_approved_user": "✅ Subscription payment approved; usage is included in your daily plan quotas.",
        "pay_rejected_user": "❌ Payment request #{req_id} was not approved. Contact support.",
        "ref_bonus_user": "Referral rewards are disabled; subscription quotas remain unchanged.",
        "free_list_err": "⚠️ Failed to fetch free models.\n{err}",
        "retry_btn": "↻ Retry",
        "no_cat_models": "No models found in category \"{cat}\" for this provider.",
        "back_to_cats": "↩️ Back to Categories",
        "loading_models": "Fetching models...",
        "fetch_models_btn": "🔄 Fetch Models",
        "list_expired": "Model list expired; fetch again.",
        "img_model_picked": "Image model selected: {model_id}",
        "back_to_img": "↩️ Back to Image Studio",
        "back_to_free_txt": "↩️ Back to Free Text Models",
        "pick_other_img_model": "↩️ Choose Another Model",
        "admin_pw_missing": "Admin password is not set. Set ADMIN_PASSWORD in .env.",
        "admin_pw_locked_sec": "⛔ Too many failed attempts; login locked for {sec}s.",
        "vip_daily_cap_fa": "⛔ Daily VIP limit ({lim} tokens) reached. Remaining today: {rem:.1f} tokens.",
        "img_no_rate": "⛔ No valid rate configured for this model; request cancelled.",
        "img_reserve_desc": "Temporary KayaAI image reservation; settled after real usage",
        "img_refund_nocost": "Image refund; no valid cost in KayaAI response",
        "img_settle_desc": "Image settlement {model}; src={src}; wallet_tenths={tenths}; {note}",
        "img_done_cap_short": "✅ Image generated\nModel: {model}",
        "img_refund_err": "Image refund for failed KayaAI image",
        "img_free_limit_btn": "👑 Subscription",
        "img_free_job_cap": "Generated | Job: {job_id}",
        "img_free_bad_url": "Image received, but URL format is unrecognized.",
        "img_free_err_prefix": "⚠️ Image error:\n{err}",
        "txt_no_rate_msg": "⛔ No valid rate configured for this model; request not sent.",
        "txt_min_bal_msg": "⛔ This model requires an eligible paid subscription. Upgrade your plan to continue.",
        "txt_reserve_desc": "Temporary KayaAI text reservation; model={model}",
        "txt_refund_nocost": "Text refund; no valid cost or usage",
        "txt_no_cost_err": "Cost details were not received for this reply; no balance was charged and reservation was released.",
        "txt_settle_desc": "Text settlement {model}; src={src}; wallet_tenths={tenths}; {note}",
        "txt_refund_err": "Refund for failed KayaAI text message",
        "err_402": "\n\n⚠️ Insufficient credit or budget for this provider.",
        "err_429": "\n\n⚠️ Rate limit or quota temporarily reached.",
        "err_401": "\n\n⚠️ Check your subscription quota and service status.",
        "admin_approve_btn": "✅ Approve",
        "admin_reject_btn": "❌ Reject",
        "admin_panel_btn": "🔐 Admin Panel",
        "admin_backup_done": "✅ Backup created: {path}",
        "admin_promo_usage": "Wallet promo codes are disabled; subscription pricing is managed through subscription invoices.",
        "admin_promo_bad_num": "Invalid numeric values.",
        "admin_promo_ok": "Wallet promo codes are disabled.",
        "admin_no_ledger": "No paid ledger entries yet.",
        "admin_no_payments": "No pending payments.",
        "admin_pay_item": "💳 Request #{id} | User {uid}\n{tokens} tokens | {amount:,} Rial",
        "pay_already_done": "This request does not exist or was already submitted.",
        "pay_concurrent": "This request was processed concurrently.",
        "pay_cancel_fail": "Cannot cancel this invoice.",
        "pay_notify_err": "\n(Could not notify user; bot may be blocked.)",
        "pay_approved_admin": "✅ Payment #{req_id} approved; {tokens} tokens added to user {uid}.{err}",
        "pay_rejected_admin": "Payment request #{req_id} rejected.{err}",
        "pay_ref_bonus_admin": "🎉 Your invited friend completed their first purchase and {bonus} bonus tokens were added to your wallet!",
        "pay_admin_alert": "💳 <b>New Payment Notice</b>\nUser: <code>{uid}</code>\nRequest: #{req_id}\nPack: {tokens} tokens\nAmount: <b>{amount:,} Rial</b>",
        "web_sources_hdr": "\n\n🌐 <b>Web Search Sources:</b>",
    },
}

def t(lang: str, key: str, **kwargs) -> str:
    lang = "en" if lang == "en" else "fa"
    tmpl = L10N.get(lang, L10N["fa"]).get(key, L10N["fa"].get(key, key))
    return tmpl.format(**kwargs) if kwargs else tmpl


def wallet_ensure(user_id):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO wallets(user_id) VALUES(?)", (user_id,))

def wallet_balance(user_id):
    wallet_ensure(user_id)
    with db() as c:
        r=c.execute("SELECT * FROM wallets WHERE user_id=?", (user_id,)).fetchone()
    return r

def wallet_reserve(user_id, tenths, kind, description, *, retain_on_recovery=False, model="unknown", started_at=None):
    """Atomically reserve funds; optionally persist a recovery guard for streamed requests."""
    tenths = int(tenths)
    if tenths <= 0:
        return False
    now=datetime.now(timezone.utc).isoformat()
    with db() as c:
        c.execute("INSERT OR IGNORE INTO wallets(user_id) VALUES(?)", (user_id,))
        cur=c.execute("UPDATE wallets SET balance_tenths=balance_tenths-?, spent_tenths=spent_tenths+?, "
                      "text_messages=text_messages+?, image_count=image_count+? "
                      "WHERE user_id=? AND balance_tenths>=?",
                      (tenths,tenths,1 if kind=='text' else 0,1 if kind=='image' else 0,user_id,tenths))
        if cur.rowcount != 1:
            return False
        c.execute("INSERT INTO wallet_transactions(user_id,delta_tenths,kind,description,created_at) VALUES(?,?,?,?,?)",
                  (user_id,-tenths,kind,description,now))
        hold_id = c.execute("INSERT INTO wallet_holds(user_id,tenths,kind,created_at) VALUES(?,?,?,?)",
                            (user_id, tenths, kind, now)).lastrowid
        if retain_on_recovery:
            # Keep the hold protected even if the process dies before the first SSE delta
            # or before the provider's final usage chunk arrives.
            c.execute("""INSERT OR IGNORE INTO billing_reconciliations
                (hold_id,user_id,kind,model,started_at,response_id,usage_json,reserved_tenths,
                 delivered,status,detail,created_at)
                VALUES(?,?,?,?,?,'','{}',?,0,'pending',?,?)""",
                (int(hold_id),int(user_id),str(kind),str(model),str(started_at or now),tenths,
                 "stream request in progress; provider usage not yet confirmed",now))
    return hold_id

def wallet_refund(user_id, tenths, kind, description, refund_key=None, hold_id=None, *, resolve_reconciliation=True):
    tenths = int(tenths)
    if tenths <= 0:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        if hold_id and c.execute("DELETE FROM wallet_holds WHERE id=?", (hold_id,)).rowcount != 1:
            return False  # already returned by startup recovery
        if refund_key:
            cur = c.execute(
                "INSERT OR IGNORE INTO refund_keys(refund_key,user_id,tenths,created_at) VALUES(?,?,?,?)",
                (str(refund_key), int(user_id), tenths, now),
            )
            if cur.rowcount != 1:
                return False
        c.execute("UPDATE wallets SET balance_tenths=balance_tenths+?, spent_tenths=MAX(0,spent_tenths-?), "
                  "text_messages=MAX(0,text_messages-?), image_count=MAX(0,image_count-?) WHERE user_id=?",
                  (tenths, tenths, 1 if kind == 'text' else 0, 1 if kind == 'image' else 0, user_id))
        c.execute("INSERT INTO wallet_transactions(user_id,delta_tenths,kind,description,created_at) VALUES(?,?,?,?,?)",
                  (user_id, tenths, 'refund', description, now))
        if hold_id is not None and resolve_reconciliation:
            c.execute("""UPDATE billing_reconciliations SET status='resolved',resolved_at=?,
                detail=CASE WHEN COALESCE(detail,'')='' THEN 'reservation refunded' ELSE detail || '; reservation refunded' END
                WHERE hold_id=? AND status='pending'""", (now, int(hold_id)))
    return True

def recover_wallet_holds():
    """Return reservations left open when the bot was stopped mid-request."""
    with db() as c:
        holds = c.execute("""SELECT h.id,h.user_id,h.tenths,h.kind FROM wallet_holds h
            LEFT JOIN billing_reconciliations r ON r.hold_id=h.id AND r.status='pending'
            WHERE r.id IS NULL""").fetchall()
    for h in holds:
        wallet_refund(h["user_id"], h["tenths"], h["kind"], "بازگشت رزرو ناتمام پس از راه‌اندازی مجدد", hold_id=h["id"])
    return len(holds)

def wallet_add_tokens(user_id, tokens, description, payment_id=None, kind="purchase"):
    tenths=int(tokens)*10; now=datetime.now(timezone.utc).isoformat()
    with db() as c:
        c.execute("INSERT OR IGNORE INTO wallets(user_id) VALUES(?)", (user_id,))
        c.execute("UPDATE wallets SET balance_tenths=balance_tenths+?, purchased_tenths=purchased_tenths+? WHERE user_id=?",
                  (tenths, tenths if kind == "purchase" else 0, user_id))
        c.execute("INSERT INTO wallet_transactions(user_id,delta_tenths,kind,description,created_at) VALUES(?,?,?,?,?)",
                  (user_id,tenths,kind,description,now))

def wallet_create_payment(user_id, tokens):
    now_dt = datetime.now(timezone.utc); now = now_dt.isoformat()
    cutoff = (now_dt - timedelta(hours=PAYMENT_EXPIRE_HOURS)).isoformat()
    base = int(tokens) * TOKEN_PRICE_RIAL
    open_states = "('awaiting_payment','awaiting_reference','review')"
    with db() as c:
        c.execute("UPDATE payment_requests SET status='expired' WHERE status IN ('awaiting_payment','awaiting_reference') AND created_at<?", (cutoff,))
        used = {r[0] for r in c.execute(f"SELECT amount_rial FROM payment_requests WHERE status IN {open_states}")}
        amount, n = base, 0
        while amount in used and n < 99:
            n += 1; amount = base + n * 100
        cur = c.execute("INSERT INTO payment_requests(user_id,tokens,amount_rial,status,created_at,plan) VALUES(?,?,?,'awaiting_payment',?,'wallet')",
                        (user_id, int(tokens), amount, now))
        return cur.lastrowid, amount


def calc_profit_tenths(wallet_tenths: int) -> int:
    """Profit portion of a sale amount, using the same margin/markup policy as apply_profit."""
    sale = int(wallet_tenths)
    if sale <= 0:
        return 0
    p = Decimal(str(PROFIT_PERCENT)) / Decimal("100")
    sale_value = Decimal(sale)
    if PROFIT_MODE == "margin":
        profit = sale_value * p
    elif PROFIT_MODE == "markup":
        profit = sale_value * p / (Decimal("1") + p)
    else:
        raise ValueError("Invalid profit mode")
    return max(0, int(profit.to_integral_value(rounding=ROUND_CEILING)))

def record_paid_ledger(user_id: int, kind: str, model: str, source: str,
                       sale_tenths: int, detail: str = "", actual_provider_cost_toman=None):
    if sale_tenths <= 0:
        return
    sale_toman = sale_tenths * (TOKEN_PRICE_RIAL / 100.0)
    if actual_provider_cost_toman is None:
        m = re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)", str(detail))
        if m:
            actual_provider_cost_toman = float(m.group(1))
    if actual_provider_cost_toman is None or not math.isfinite(float(actual_provider_cost_toman)):
        # Do not manufacture a 25% profit figure when actual upstream cost is unknown.
        cost_toman = 0.0
        profit_tenths = 0
        detail = (detail + " [profit_unverified]")[:500]
    else:
        cost_toman = max(0.0, float(actual_provider_cost_toman))
        profit_tenths = int(math.floor((sale_toman - cost_toman) / (TOKEN_PRICE_RIAL / 100.0)))
    with db() as c:
        c.execute(
            """INSERT INTO paid_ledger(ts,user_id,kind,model,source,provider_cost_toman,sale_tenths,profit_tenths,detail)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (datetime.now(timezone.utc).isoformat(), int(user_id), kind, str(model), str(source),
             float(cost_toman), int(sale_tenths), int(profit_tenths), (detail or "")[:500]),
        )

def wallet_text(user_id, lang="fa"):
    """Compatibility shim: customer wallet screens now lead to subscriptions."""
    return subscription_text(user_id, lang=lang)

def wallet_keyboard(lang="fa"):
    """No customer top-up UI; retain legacy wallet ledger internally."""
    is_en = lang == "en"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👑 Subscription" if is_en else "اشتراک 👑", callback_data="subscriptions")],
        [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
    ])

def wallet_invoice_keyboard(lang="fa", request_id=0, pay_url=None):
    """Inline actions shown after a monthly subscription is selected."""
    is_en = (lang == "en")
    rows = []
    if pay_url:
        rows.append([InlineKeyboardButton(
            "🌐 Pay Online" if is_en else "پرداخت 🌐 آنلاین",
            url=pay_url,
        )])
        rows.append([InlineKeyboardButton(
            "🔎 Verify Payment" if is_en else "بررسی 🔎 وضعیت پرداخت",
            callback_data=f"payment:verify:{int(request_id)}",
        )])
    rows.append([InlineKeyboardButton(
        "✅ I Have Paid" if is_en else "پرداخت ✅ را انجام دادم",
        callback_data=f"payment:submitted:{int(request_id)}",
    )])
    rows.append([
        InlineKeyboardButton(
            "🗑 Cancel" if is_en else "لغو 🗑 فاکتور",
            callback_data=f"payment:cancel:{int(request_id)}",
        ),
        InlineKeyboardButton(t(lang, "back_to_wallet"), callback_data="wallet"),
    ])
    rows.append([InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")])
    return InlineKeyboardMarkup(rows)

def selected_provider(user_id: int) -> str:
    with db() as c:
        row = c.execute("SELECT provider FROM settings WHERE user_id=?", (user_id,)).fetchone()
        return row["provider"] if row else "inferway"

def set_provider(user_id: int, provider: str):
    with db() as c:
        c.execute("INSERT INTO settings(user_id,provider) VALUES(?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider",
                  (user_id, provider))

def selected_model(user_id: int, provider: str) -> str:
    with db() as c:
        row = c.execute("SELECT model FROM user_models WHERE user_id=? AND provider=?", (user_id, provider)).fetchone()
    if row:
        saved_model = row["model"]
        # Only the six explicitly approved subscription text models are valid.
        if provider == "kaya" and not subscription_model_allowed(user_id, saved_model, "text"):
            return "openai/gpt-6-luna"
        return saved_model
    if provider == "kaya":
        return "openai/gpt-6-luna"
    return PROVIDERS[provider]["model"]

def set_model(user_id: int, provider: str, model: str):
    with db() as c:
        c.execute("INSERT INTO user_models(user_id,provider,model) VALUES(?,?,?) "
                  "ON CONFLICT(user_id,provider) DO UPDATE SET model=excluded.model", (user_id, provider, model))


def kaya_image_execution_model(model: str) -> str:
    """Return the non-Batch model ID supported by the synchronous image endpoint.

    KayaAI advertises both regular and :batch IDs in /v1/models, but
    /images/generations rejects the Batch variant. Keep pricing/catalog IDs
    separate from the ID sent to the synchronous generation endpoint.
    """
    value = str(model or "").strip()
    if value == "google/gemini-3.1-flash-lite-image:batch":
        return "google/gemini-3.1-flash-lite-image"
    if value == "google/gemini-nano-banana-3:batch":
        return "google/gemini-nano-banana-3"
    return value


APP_REQUEST_SELECTION = contextvars.ContextVar("drn_app_request_selection", default=None)

def selected_image_model(user_id: int) -> str:
    app_selection = APP_REQUEST_SELECTION.get()
    if app_selection and int(app_selection.get("user_id", 0)) == int(user_id) and app_selection.get("image_model") is not None:
        selected = str(app_selection.get("image_model") or "").strip()
        return selected if selected == "drn-auto-free" else kaya_image_execution_model(selected)
    with db() as c:
        row = c.execute("SELECT model FROM image_settings WHERE user_id=?", (user_id,)).fetchone()
    model = kaya_image_execution_model(row["model"] if row else "")
    if model and not subscription_model_allowed(user_id, model, "image"):
        return "google/gemini-3.1-flash-lite-image"
    return model

def selected_image_provider(user_id: int) -> str:
    app_selection = APP_REQUEST_SELECTION.get()
    if app_selection and int(app_selection.get("user_id", 0)) == int(user_id) and app_selection.get("image_provider") is not None:
        return str(app_selection.get("image_provider") or "horde")
    with db() as c:
        row = c.execute("SELECT provider FROM image_settings WHERE user_id=?", (user_id,)).fetchone()
    return row["provider"] if row else "horde"

def set_image_model(user_id: int, model: str, provider: str = "horde"):
    with db() as c:
        c.execute("INSERT INTO image_settings(user_id,provider,model) VALUES(?,?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider, model=excluded.model",
                  (user_id, provider, model))

KAYA_IMAGE_MODELS = [
    ("google/gemini-3.1-flash-lite-image", "⚡ Gemini 3.1 Flash Lite Image · GO"),
    ("google/gemini-nano-banana-3", "🍌 Nano Banana 3 · PLUS"),
    ("openai/gpt-5.4-image-2", "🎨 GPT-5.4 Image 2 · PRO"),
]
KAYA_IMAGE_MODELS_EN = [
    ("google/gemini-3.1-flash-lite-image", "⚡ Gemini 3.1 Flash Lite Image · GO"),
    ("google/gemini-nano-banana-3", "🍌 Nano Banana 3 · PLUS"),
    ("openai/gpt-5.4-image-2", "🎨 GPT-5.4 Image 2 · PRO"),
]
def get_kaya_image_models(lang="fa"):
    return KAYA_IMAGE_MODELS_EN if lang == "en" else KAYA_IMAGE_MODELS

# Exact KayaAI usage-history aliases for the eight approved subscription models.
# No substring/fuzzy matching is allowed for billing or price attribution.
KAYA_MODEL_USAGE_ALIASES = {
    "openai/gpt-5-nano": {"openai/gpt-5-nano"},
    "deepseek/deepseek-v4.1-flash-1214": {"deepseek/deepseek-v4.1-flash-1214"},
    "openai/gpt-6-luna": {"openai/gpt-6-luna", "~openai/gpt-luna-latest"},
    "anthropic/claude-haiku-5.5": {"anthropic/claude-haiku-5.5", "~anthropic/claude-haiku-latest"},
    "deepseek/deepseek-v4.1-flash-1017": {"deepseek/deepseek-v4.1-flash-1017"},
    "anthropic/claude-sonnet-5.6": {"anthropic/claude-sonnet-5.6"},
    "openai/gpt-6.3-astra": {"openai/gpt-6.3-astra", "~openai/gpt-astra-latest"},
    "anthropic/claude-fable-5.2": {"anthropic/claude-fable-5.2", "~anthropic/claude-fable-latest"},
    "google/gemini-3.1-flash-lite-image:batch": {"google/gemini-3.1-flash-lite-image:batch", "google/gemini-3.1-flash-lite-image"},
    "google/gemini-nano-banana-3": {"google/gemini-nano-banana-3"},
    "openai/gpt-5.4-image-2": {"openai/gpt-5.4-image-2"},
}

def kaya_usage_model_matches(expected_model, actual_model):
    expected = str(expected_model or "").strip().lower()
    actual = str(actual_model or "").strip().lower()
    aliases = KAYA_MODEL_USAGE_ALIASES.get(expected, {expected})
    return actual in {str(x).strip().lower() for x in aliases}


def _kaya_usage_dicts(value, max_depth=10):
    """Yield nested usage dictionaries without assuming one fixed API envelope."""
    stack = [(value, 0)]
    seen = set()
    while stack:
        current, depth = stack.pop()
        if depth > max_depth or not isinstance(current, (dict, list)):
            continue
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        if isinstance(current, dict):
            yield current
            for child in current.values():
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
        else:
            for child in current:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def kaya_usage_history_models(item):
    """Collect exact model identifiers from nested KayaAI history structures."""
    if not isinstance(item, dict):
        return set()
    keys = ("model", "model_id", "modelId", "model_name", "modelName", "requested_model",
            "requestedModel", "slug")
    found = set()
    for node in _kaya_usage_dicts(item):
        for key in keys:
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                found.add(value.strip().lower())
            elif isinstance(value, dict):
                for subkey in ("id", "name", "model", "slug"):
                    subvalue = value.get(subkey)
                    if isinstance(subvalue, str) and subvalue.strip():
                        found.add(subvalue.strip().lower())
    return found

def kaya_usage_history_model(item):
    """Compatibility accessor: return the first exact model ID in a history row."""
    values = kaya_usage_history_models(item)
    return sorted(values)[0] if values else ""


def _kaya_model_exact_key(value):
    """Normalize provider prefix, batch suffix, case and separators only."""
    value = str(value or "").strip().lower()
    if "/" in value:
        value = value.rsplit("/", 1)[1]
    value = re.sub(r":batch$", "", value)
    return re.sub(r"[^a-z0-9]", "", value)


def kaya_usage_history_matches_model(item, expected_model):
    """Match canonical IDs to exact normalized IDs/display names in usage history."""
    expected = str(expected_model or "").strip().lower()
    candidates = kaya_usage_history_models(item)
    aliases = KAYA_MODEL_USAGE_ALIASES.get(expected, {expected})
    allowed = {str(x).strip().lower() for x in aliases}
    # KayaAI can report the synchronous ID while the catalog uses :batch.
    if expected.endswith(":batch"):
        allowed.add(expected[:-6])
    else:
        allowed.add(expected + ":batch")
    allowed_keys = {_kaya_model_exact_key(x) for x in allowed if x}
    return bool(candidates & allowed) or any(_kaya_model_exact_key(x) in allowed_keys for x in candidates)


def kaya_usage_history_credits(item):
    """Return only explicitly credit-denominated usage fields; never guess currency."""
    if not isinstance(item, dict):
        return None
    credit_keys = ("credits", "credit", "total_credits", "totalCredits", "charged_credits",
                   "chargedCredits", "cost_credits", "costCredits", "amount_credits",
                   "amountCredits", "credits_used", "creditsUsed")
    for node in _kaya_usage_dicts(item):
        for key in credit_keys:
            raw = node.get(key)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                return value
    return None


def kaya_usage_history_is_billable(item):
    """Require explicit success and positive explicitly credit-denominated charge."""
    if not isinstance(item, dict):
        return False
    successful = {"success", "succeeded", "completed", "complete", "ok"}
    failed = {"failed", "failure", "error", "cancelled", "canceled", "rejected",
              "insufficient_credits", "timeout", "timed_out"}
    statuses = []
    for node in _kaya_usage_dicts(item):
        for key in ("status", "state"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                statuses.append(value.strip().lower())
    return bool(statuses) and not any(value in failed for value in statuses) \
        and any(value in successful for value in statuses) \
        and kaya_usage_history_credits(item) is not None

def kaya_usage_history_is_recent(item, days=30):
    """Accept only dated usage rows from the recent pricing observation window."""
    if not isinstance(item, dict):
        return False
    raw = None
    for node in _kaya_usage_dicts(item):
        for key in ("createdAt", "created_at", "timestamp", "created", "date"):
            if node.get(key) is not None:
                raw = node.get(key)
                break
        if raw is not None:
            break
    created = _parse_site_time(raw)
    if created is None:
        return False
    now = datetime.now(timezone.utc)
    age = (now - created.astimezone(timezone.utc)).total_seconds()
    return 0 <= age <= max(1, int(days)) * 86400


def kaya_usage_history_type_matches(item, expected_type):
    """Validate modality when present; exact allowlisted model remains mandatory."""
    if not isinstance(item, dict):
        return False
    aliases = {"image": ("image", "generation", "images"),
               "chat": ("chat", "text", "completion", "completions")}.get(expected_type, (expected_type,))
    opposite = {"image": ("chat", "text", "completion"),
                "chat": ("image", "generation")}.get(expected_type, ())
    observed = []
    for node in _kaya_usage_dicts(item):
        for key in ("requestType", "request_type", "type", "modality", "task_type"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                observed.append(value.strip().lower())
    if not observed:
        return True
    if any(alias in value for value in observed for alias in opposite):
        return False
    return any(alias in value for value in observed for alias in aliases)

# Provider-specific free-tier rules. Missing pricing is never treated as free.
# v2.51: a deliberately small shortlist of seven provider/model slots.
# The same underlying model may appear on two providers; this gives users a
# practical fallback if one provider is busy or rate-limited.
CURATED_FREE_MODEL_IDS = {
    "inferway": {
        "qwen/qwen4-35b-a3b-uncensored",
        "inferway/qwen3.8-27b-uncensored",
    },
    "kitani": {
        "qwen/qwen4-35b-a3b-uncensored",
        "qwen/qwen4-35b-a3b-abliterated",
        "qwen/qwen3.8-27b-uncensored",
    },
    "apillmfree": {"free-ai"},
}

FREE_MODEL_RULES = {
    "inferway": {
        "qwen/qwen4-35b-a3b-uncensored": ("رایگان · تا ۲,۰۰۰,۰۰۰ توکن معادل در روز", "free"),
        "inferway/qwen3.8-27b-uncensored": ("رایگان · تا ۶۰۰,۰۰۰ توکن معادل در روز", "free"),
    },
    "kitani": {
        "qwen/qwen4-35b-a3b-uncensored": ("رایگان · ۲۰۰ درخواست در روز", "free"),
        "qwen/qwen4-35b-a3b-abliterated": ("رایگان · ۲۰۰ درخواست در روز", "free"),
        "qwen/qwen3.8-27b-uncensored": ("رایگان · ۲۰۰ درخواست در روز", "free"),
    },
    "apillmfree": {
        "free-ai": ("رایگان · تا ۱۰,۰۰۰ درخواست و ۱۰M توکن در روز، اشتراکی بر اساس IP", "free"),
    },
}
# Human-readable summaries shown beside each curated free model in v2.52.
FREE_MODEL_DESCRIPTIONS = {
    ("inferway", "qwen/qwen4-35b-a3b-uncensored"): "Qwen4 35B-A3B Uncensored — مدل MoE قدرتمند برای گفت‌وگوی عمومی، استدلال و کدنویسی؛ نسخه کم‌امتناع‌تر. سهمیه اعلامی: تا ۲ میلیون توکن معادل در روز.",
    ("inferway", "inferway/qwen3.8-27b-uncensored"): "Qwen3.8 27B Uncensored — مدل عمومی ۲۷B با تمرکز بر پاسخ‌های آزادتر و کارهای متنی؛ سهمیه اعلامی: تا ۶۰۰ هزار توکن معادل در روز.",
    ("kitani", "qwen/qwen4-35b-a3b-uncensored"): "Qwen4 35B-A3B Uncensored — مناسب گفت‌وگو، تحلیل و کدنویسی؛ نسخه کم‌امتناع‌تر. سهمیه اعلامی: ۲۰۰ درخواست در روز.",
    ("kitani", "qwen/qwen4-35b-a3b-abliterated"): "Qwen4 35B-A3B Abliterated — نسخه دست‌کاری‌شده برای کاهش امتناع؛ مناسب آزمایش و گفت‌وگوی آزادتر. سهمیه: ۲۰۰ درخواست در روز.",
    ("kitani", "qwen/qwen3.8-27b-uncensored"): "Qwen3.8 27B Uncensored — مدل متنی عمومی برای تحلیل و مکالمه با امتناع کمتر؛ سهمیه: ۲۰۰ درخواست در روز.",
    ("apillmfree", "free-ai"): "Free-AI — گزینه عمومی برای چت و پرسش‌وپاسخ؛ جزئیات معماری/نسخه مدل از API شفاف نیست. سقف اعلامی سرویس: تا ۱۰هزار درخواست و ۱۰ میلیون توکن در روز، اشتراکی بر اساس IP.",
}

FREE_MODEL_DESCRIPTIONS_EN = {
    ("inferway", "qwen/qwen4-35b-a3b-uncensored"): "Qwen4 35B-A3B Uncensored — Capable MoE model for chat, reasoning & coding. Published quota: up to 2M equivalent tokens/day.",
    ("inferway", "inferway/qwen3.8-27b-uncensored"): "Qwen3.8 27B Uncensored — 27B model for general text and freer responses. Published quota: up to 600K equivalent tokens/day.",
    ("kitani", "qwen/qwen4-35b-a3b-uncensored"): "Qwen4 35B-A3B Uncensored — Chat, analysis & coding. Published quota: 200 req/day.",
    ("kitani", "qwen/qwen4-35b-a3b-abliterated"): "Qwen4 35B-A3B Abliterated — Reduced-refusal variant for testing. Quota: 200 req/day.",
    ("kitani", "qwen/qwen3.8-27b-uncensored"): "Qwen3.8 27B Uncensored — General text & conversation. Quota: 200 req/day.",
    ("apillmfree", "free-ai"): "Free-AI — General chat & Q&A. Shared IP limit: up to 10,000 req & 10M tokens/day.",
}

PROVIDER_FREE_NOTES_EN = {
    "inferway": "Registered free account: daily quota applies only to listed models.",
    "kitani": "Verified account: 200 req/day & 20 req/min on curated free models.",
    "apillmfree": "Shared IP free tier: up to 10,000 req & 10M tokens/day.",
    "horde": "Community-hosted free tier; queue times and worker availability vary.",
}

PROVIDER_FREE_NOTES = {
    "inferway": "حساب رایگان ثبت‌شده: سهمیه روزانه فقط برای مدل‌های مشخص‌شده؛ مدل‌های دیگر ممکن است پولی باشند.",
    "kitani": "پس از ساخت حساب و تأیید ایمیل: ۲۰۰ درخواست در روز و ۲۰ درخواست در دقیقه؛ فقط چهار مدل مشخص‌شده رایگان‌اند.",
    "apillmfree": "سرویس رایگان با محدودیت اشتراکی IP؛ سقف اعلام‌شده ۱۰,۰۰۰ درخواست و ۱۰ میلیون توکن در روز.",
    "horde": "سرویس جامعه‌محور و رایگان؛ ظرفیت داوطلبانه و اولویت صف متغیر است. بعضی تنظیمات/اولویت‌ها ممکن است به Kudos نیاز داشته باشند.",
}

def _numeric_price_values(value):
    found = []
    if isinstance(value, dict):
        for child in value.values(): found.extend(_numeric_price_values(child))
    elif isinstance(value, (list, tuple)):
        for child in value: found.extend(_numeric_price_values(child))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        found.append(float(value))
    elif isinstance(value, str):
        cleaned = value.strip().replace("$", "").replace(",", "")
        try: found.append(float(cleaned))
        except ValueError: pass
    return found

def classify_model(provider: str, model_id: str, item=None):
    """Return status free/paid/unknown and an explanatory note."""
    item = item if isinstance(item, dict) else {}
    for flag in ("free", "is_free", "free_tier"):
        if item.get(flag) is True:
            return "free", "ارائه‌دهنده این مدل را رایگان علامت زده است."
    # Published free-tier entitlement overrides the standard token price:
    # these models may have a paid rate after the daily free allowance is used.
    rule = FREE_MODEL_RULES.get(provider, {}).get(model_id)
    if rule: return rule[1], rule[0]
    if provider == "horde": return "free", PROVIDER_FREE_NOTES["horde"]
    if provider == "kaya":
        return "paid", "مدل پولی؛ قیمت دقیق در پنل بررسی می‌شود."
    pricing = item.get("pricing") or item.get("cost") or item.get("prices")
    prices = _numeric_price_values(pricing)
    if prices:
        if all(x == 0 for x in prices): return "free", "قیمت اعلام‌شده صفر است."
        if any(x > 0 for x in prices): return "paid", "قیمت غیرصفر در اطلاعات مدل اعلام شده است."
    return "unknown", "وضعیت قیمت/سهمیه این مدل از API قابل تأیید نیست."

async def fetch_provider_models(provider: str):
    cfg = PROVIDERS[provider]
    if provider != "apillmfree" and not cfg["key"]:
        raise RuntimeError(f"کلید {cfg['label']} در .env تنظیم نشده است.")
    async with httpx.AsyncClient(timeout=25) as client:
        r = await client.get(cfg["base"] + "/models", headers=headers_for(provider))
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {parse_error(r)}")
    data = r.json()
    items = data if isinstance(data, list) else data.get("data", []) if isinstance(data, dict) else []
    models = []
    for item in items:
        if isinstance(item, str): mid, label, metadata = item, item, None
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            label = item.get("name") or mid
            metadata = item
        else: continue
        if not mid: continue
        mid = str(mid)
        status, note = classify_model(provider, mid, metadata)
        # Keep the free-text menu focused on the seven curated slots.
        if provider in CURATED_FREE_MODEL_IDS and mid not in CURATED_FREE_MODEL_IDS[provider]:
            continue
        worker_count = 0
        if isinstance(metadata, dict):
            for field in ("workers", "worker_count", "count", "online_workers"):
                try:
                    worker_count = max(worker_count, int(metadata.get(field) or 0))
                except (TypeError, ValueError):
                    pass
        models.append((mid, str(label), status, note, worker_count))
    priority = {"free": 0, "paid": 1, "unknown": 2}
    seen, unique = set(), []
    for model in models:
        if model[0] not in seen:
            seen.add(model[0]); unique.append(model)
    if provider == "horde":
        # AI Horde is volunteer-hosted and changes constantly. Choose one
        # currently listed free model, preferring worker metadata when exposed,
        # then this bot's successful-use count, then a stable alphabetical tie-break.
        popularity = model_popularity(provider)
        unique.sort(key=lambda x: (-x[4], -popularity.get(x[0], 0), x[1].lower()))
        unique = unique[:1]
        unique = [(*m[:4],) for m in unique]
    else:
        unique.sort(key=lambda x: (priority.get(x[2], 3), x[1].lower()))
        unique = [(*m[:4],) for m in unique]
    if not unique: raise RuntimeError("هیچ‌یک از مدل‌های منتخب رایگان در endpoint این سرویس پیدا نشد؛ فهرست مدل‌ها یا سهمیه رایگان را بررسی کن.")
    return unique

async def fetch_curated_free_text_models(lang: str = "fa"):
    """Fetch only the seven curated free slots across all four free providers."""
    is_en = (lang == "en")
    providers = ("inferway", "kitani", "apillmfree", "horde")
    combined, provider_ids, failures, seen_keys = [], [], [], set()
    results = await asyncio.gather(*(fetch_provider_models(x) for x in providers), return_exceptions=True)
    for provider, entries in zip(providers, results):
        if isinstance(entries, BaseException):
            failures.append(f"{PROVIDERS[provider]['label']}: {str(entries)[:180]}")
            continue
        for mid, label, status, note in entries:
            if status != "free":
                continue
            # AI Horde contributes one currently available community-hosted model.
            if provider != "horde" and mid not in CURATED_FREE_MODEL_IDS.get(provider, set()):
                continue
            desc = (FREE_MODEL_DESCRIPTIONS_EN if is_en else FREE_MODEL_DESCRIPTIONS).get((provider, mid))
            if provider == "horde":
                desc = (
                    f"{clean_model_label(label)} — Community-hosted free model; speed and queue wait depend on active workers."
                    if is_en else
                    f"{clean_model_label(label)} — مدل جامعه‌محور و رایگان؛ کیفیت و سرعت به مدل و تعداد داوطلبان آنلاین بستگی دارد و ممکن است صف انتظار داشته باشد."
                )
            if not desc:
                desc = (
                    f"{label} — Free model on this provider; quotas may change."
                    if is_en else
                    f"{label} — مدل رایگان این سرویس؛ ویژگی‌ها و سهمیه دقیق ممکن است با تغییرات ارائه‌دهنده عوض شود."
                )
            key = canonical_model_key(mid)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            combined.append((mid, clean_model_label(label), "free", desc))
            provider_ids.append(provider)
    if not combined:
        detail = "\n".join(failures)
        raise RuntimeError("هیچ‌یک از مدل‌های منتخب رایگان در حال حاضر از سرویس‌ها دریافت نشد." + ("\n" + detail if detail else ""))
    # Keep a deterministic order: Inferway, Kitani, API LLM Free, then AI Horde.
    return combined, provider_ids, failures

async def fetch_horde_image_models():
    """Fetch the live AI Horde image catalogue and keep only its top 7 models.

    Ranking is based on the active-worker count reported by AI Horde. Ties are
    broken alphabetically so that the menu remains stable between refreshes.
    """
    headers = {"apikey": HORDE_API_KEY, "Client-Agent": HORDE_CLIENT_AGENT}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get("https://aihorde.net/api/v2/status/models", headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"AI Horde HTTP {r.status_code}: {parse_error(r)}")
    data = r.json()
    ranked_models = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("name"):
                name = str(item["name"])
                workers = item.get("count")
                if workers is None:
                    workers = item.get("workers")
                if workers is None:
                    workers = item.get("worker_count")
                try:
                    worker_count = max(0, int(workers or 0))
                except (TypeError, ValueError):
                    worker_count = 0
                note = "رایگان؛ ظرفیت داوطلبانه و صف متغیر"
                if workers is not None:
                    note += f" · کارگر فعال: {worker_count}"
                ranked_models.append((name, name, "free", note, worker_count))
    if not ranked_models:
        raise RuntimeError("فهرست مدل تصویری از AI Horde خالی بود.")

    # Show only seven models, preferring those with the most active workers.
    ranked_models.sort(key=lambda model: (-model[4], model[1].lower()))
    return [model[:4] for model in ranked_models[:7]]

def image_model_summary(label: str, note: str = "", lang: str = "fa") -> str:
    """Curated short capability notes; unknown models are described conservatively."""
    key = str(label).strip().lower().replace("_", "-")
    if lang == "en":
        curated = [
            (("albedobase xl 3.1",), "General-purpose SDXL model favoring realistic photos and fine detail; great for portraits and scenes."),
            (("albedobase xl",), "Versatile SDXL model for realistic images, portraits, landscapes, and general scenes."),
            (("juggernaut xl",), "Multi-purpose SDXL model focused on cinematic, detailed outputs."),
            (("wai-nsfw-illustrious", "wai nsfw illustrious"), "Illustrious/SDXL model focused on anime, 2D illustration, and character art."),
            (("anima-turbo",), "Fast anime-leaning model for quick drafts and stylized characters."),
            (("meinamix",), "Anime/2D illustration style model for characters, portraits, and artwork."),
            (("z-image-turbo",), "Turbo model for rapid drafts and general image generation."),
        ]
        summary = next((desc for names, desc in curated if any(n in key for n in names)),
                       "Free community image model; exact capabilities cannot be confirmed from the name alone.")
        worker_text = "Active worker count not reported in live feed."
        if "· کارگر فعال: " in note:
            worker_text = "Reported active workers: " + note.split("· کارگر فعال: ", 1)[1].strip() + "."
        return summary + "\n" + worker_text
    curated = [
        (("albedobase xl 3.1",), "مدل SDXL همه‌منظوره با گرایش به تصویرهای واقع‌گرایانه و جزئیات بالا؛ مناسب پرتره، منظره و تصاویر عمومی."),
        (("albedobase xl",), "مدل SDXL همه‌منظوره؛ مناسب تصویرهای واقع‌گرایانه، پرتره، منظره و صحنه‌های متنوع."),
        (("juggernaut xl",), "مدل SDXL چندمنظوره با تمرکز بر خروجی واقع‌گرایانه و سینمایی؛ مناسب پرتره و صحنه‌های پرجزئیات."),
        (("wai-nsfw-illustrious", "wai nsfw illustrious"), "مدل مبتنی بر Illustrious/SDXL با تمرکز بر انیمه، تصویرسازی دوبعدی و شخصیت‌پردازی؛ محتوای بزرگسالانه نیز ممکن است تولید کند."),
        (("anima-turbo",), "مدل سریعِ متمایل به انیمه و تصویرسازی؛ مناسب تولید سریع طرح‌ها و شخصیت‌های سبک‌انیمه."),
        (("meinamix",), "مدل سبک انیمه و تصویرسازی دوبعدی؛ مناسب شخصیت‌ها، پرتره‌های انیمه‌ای و سبک‌های هنری."),
        (("z-image-turbo",), "مدل Turbo با هدف تولید سریع تصویر؛ مناسب آزمودن ایده‌ها و تولید سریع صحنه‌ها و تصاویر عمومی."),
    ]
    summary = next((desc for names, desc in curated if any(n in key for n in names)),
                   "مدل رایگان تولید تصویر؛ سبک و توانایی دقیق آن از نام مدل به‌تنهایی قابل تأیید نیست.")
    worker_text = "تعداد کارگر فعال در فهرست زنده اعلام نشده است."
    if "· کارگر فعال: " in note:
        worker_text = "کارگر فعال گزارش‌شده: " + note.split("· کارگر فعال: ", 1)[1].strip() + "."
    return summary + "\n" + worker_text

def model_list_summary(models, provider, lang="fa"):
    is_en = (lang == "en")
    counts = {"free": 0, "paid": 0, "unknown": 0}
    for model in models: counts[model[2]] = counts.get(model[2], 0) + 1
    if is_en:
        lines = [f"🆓 Free: {counts['free']}", f"💳 Paid: {counts['paid']}", f"❔ Unknown: {counts['unknown']}"]
        note = PROVIDER_FREE_NOTES_EN.get(provider, "")
    else:
        lines = [f"رایگان 🆓 تأییدشده: {counts['free']}", f"پولی 💳: {counts['paid']}", f"نامشخص ❔: {counts['unknown']}"]
        note = PROVIDER_FREE_NOTES.get(provider, "")
    if note: lines.extend(["", note])
    return "\n".join(lines)

MODELS_PER_PAGE = 7

def model_keyboard(models, page, prefix, selected="", popularity=None, back_callback="settings_back", lang="fa", user_id=None):
    is_en = (lang == "en")
    start = page * MODELS_PER_PAGE
    subset = models[start:start + MODELS_PER_PAGE]
    popularity = popularity or {}
    rows = []
    for offset, (mid, label, status, note) in enumerate(subset):
        mark = " ✓" if mid == selected else ""
        tag = {"free": "🆓 ", "paid": "💳 ", "unknown": "❔ "}.get(status, "")
        uses = popularity.get(mid, 0)
        rank = (f"🔥#{offset + start + 1} · {uses}x " if is_en else f"🔥#{offset + start + 1} · {uses} بار ") if uses else ""
        rows.append([InlineKeyboardButton((tag + rank + label[:30] + mark), callback_data=f"{prefix}:pick:{start + offset}")])
    nav = []
    if page > 0: nav.append(InlineKeyboardButton("⬅️ Prev" if is_en else "⬅️ قبلی", callback_data=f"{prefix}:page:{page-1}"))
    if start + MODELS_PER_PAGE < len(models): nav.append(InlineKeyboardButton("Next ➡️" if is_en else "بعدی ➡️", callback_data=f"{prefix}:page:{page+1}"))
    if nav: rows.append(nav)
    if prefix == "textmodel" and user_id is not None:
        rows.extend(text_feature_control_rows(user_id, lang))
    rows.append([
        InlineKeyboardButton("🔄 Refresh" if is_en else "دریافت 🔄 دوباره", callback_data=f"{prefix}:refresh"),
        InlineKeyboardButton("↩️ Back" if is_en else "↩️ بازگشت", callback_data=back_callback),
    ])
    return InlineKeyboardMarkup(rows)

def model_category_keyboard(lang="fa"):
    is_en = (lang == "en")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🆓 Free Models" if is_en else "مدل‌های 🆓 رایگان", callback_data="text:category:free")],
        [InlineKeyboardButton("💳 Paid Models" if is_en else "مدل‌های 💳 پولی", callback_data="text:category:paid")],
        [InlineKeyboardButton("❔ Unknown Pricing" if is_en else "قیمت ❔ نامشخص", callback_data="text:category:unknown")],
        [InlineKeyboardButton("📋 All Models" if is_en else "همه 📋 مدل‌ها", callback_data="text:category:all")],
        [InlineKeyboardButton("↩️ Back to Providers" if is_en else "↩️ بازگشت به انتخاب سرویس", callback_data="text:providers")],
    ])

def model_popularity(provider: str):
    """Successful model usage counts across this bot's users, not global internet popularity."""
    with db() as c:
        rows = c.execute(
            "SELECT model, COUNT(*) AS uses FROM usage "
            "WHERE provider=? AND kind='text' AND status='ok' AND model IS NOT NULL "
            "GROUP BY model ORDER BY uses DESC", (provider,)
        ).fetchall()
    return {str(row['model']): int(row['uses']) for row in rows}

def record_usage(user_id, provider, model, kind, usage=None, status="ok", detail="", *,
                 actual_cost_credits=None, actual_cost_toman=None, cost_source=None,
                 provider_request_id=None):
    """Persist usage and separately record only authoritative provider cost data."""
    usage = usage or {}
    p = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (p + out))
    def valid_cost(value):
        try:
            value = float(value)
            return value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError):
            return None
    actual_cost_credits = valid_cost(actual_cost_credits)
    actual_cost_toman = valid_cost(actual_cost_toman)
    try:
        model_factor, factor_source = usage_model_credit_factor(
            model, kind, usage,
            actual_cost_credits=actual_cost_credits,
            actual_cost_toman=actual_cost_toman,
        )
    except Exception:
        model_factor, factor_source = 1.0, "safe_default"
    meter_tag = f"meter_version=2;model_factor={model_factor:.6f};model_factor_source={factor_source}"
    detail = (str(detail or "")[:800] + " [drn_usage:" + meter_tag + "]").strip()
    with db() as c:
        c.execute("""INSERT INTO usage
        (ts,user_id,provider,model,kind,prompt_tokens,completion_tokens,total_tokens,
         estimated_cost_usd,status,detail,actual_cost_credits,actual_cost_toman,cost_source,provider_request_id)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (datetime.now(timezone.utc).isoformat(), user_id, provider, model, kind,
         p, out, total, None, status, (detail or "")[:1000], actual_cost_credits,
         actual_cost_toman, (cost_source or "")[:80] or None,
         str(provider_request_id)[:200] if provider_request_id else None))

def usage_summary(user_id):
    with db() as c:
        rows = c.execute("""SELECT provider, COUNT(*) n, SUM(total_tokens) tokens,
            SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok,
            SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) errors,
            SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) pending
            FROM usage WHERE user_id=? GROUP BY provider ORDER BY provider""", (user_id,)).fetchall()
        total = c.execute("SELECT COUNT(*) n, COALESCE(SUM(total_tokens),0) tokens, "
                          "SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) pending "
                          "FROM usage WHERE user_id=?", (user_id,)).fetchone()
    return rows, total

def model_usage_summary(user_id):
    with db() as c:
        return c.execute("""SELECT provider, model, COUNT(*) n,
            SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok,
            SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) errors,
            SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) pending,
            COALESCE(SUM(total_tokens),0) tokens
            FROM usage WHERE user_id=? AND model IS NOT NULL
            GROUP BY provider, model ORDER BY ok DESC, n DESC LIMIT 12""", (user_id,)).fetchall()

def save_horde_job(job_id, user_id, chat_id, model, prompt):
    with db() as c:
        c.execute("""INSERT OR REPLACE INTO horde_jobs
            (job_id,user_id,chat_id,model,prompt,created_at,status)
            VALUES(?,?,?,?,?,?, 'pending')""",
            (job_id, user_id, chat_id, model or '', prompt[:500], datetime.now(timezone.utc).isoformat()))

def pending_horde_jobs(user_id):
    with db() as c:
        return c.execute("SELECT * FROM horde_jobs WHERE user_id=? AND status='pending' ORDER BY created_at", (user_id,)).fetchall()

def finish_horde_job(job_id, status, detail=''):
    with db() as c:
        c.execute("UPDATE horde_jobs SET status=? WHERE job_id=?", (status, job_id))
        c.execute("UPDATE usage SET status=?, detail=? WHERE provider='horde' AND kind='image' AND detail=?",
                  (status, (detail or f'job={job_id}')[:1000], f'job={job_id}'))

def save_quota_snapshot(provider, remaining_requests, remaining_tokens):
    with db() as c:
        c.execute("""INSERT INTO quota_snapshots(provider,remaining_requests,remaining_tokens,captured_at)
            VALUES(?,?,?,?) ON CONFLICT(provider) DO UPDATE SET
            remaining_requests=excluded.remaining_requests, remaining_tokens=excluded.remaining_tokens,
            captured_at=excluded.captured_at""",
            (provider, str(remaining_requests) if remaining_requests is not None else None,
             str(remaining_tokens) if remaining_tokens is not None else None,
             datetime.now(timezone.utc).isoformat()))

def get_quota_snapshot(provider):
    with db() as c:
        return c.execute("SELECT * FROM quota_snapshots WHERE provider=?", (provider,)).fetchone()


async def check_service_connection(provider: str):
    started = time.monotonic()
    try:
        if provider == "horde":
            headers = {"apikey": HORDE_API_KEY, "Client-Agent": HORDE_CLIENT_AGENT}
            url = "https://aihorde.net/api/v2/status"
        else:
            cfg = PROVIDERS[provider]
            if provider != "apillmfree" and not cfg["key"]:
                return "کلید 🟡 تنظیم نشده", None
            headers = headers_for(provider)
            url = cfg["base"] + "/models"
        async with httpx.AsyncClient(timeout=18) as client:
            response = await client.get(url, headers=headers)
        elapsed = round((time.monotonic() - started) * 1000)
        if response.status_code in (200, 201):
            return "متصل 🟢", elapsed
        if response.status_code == 401:
            return "کلید 🔴 API پذیرفته نشد؛ کلید یا تنظیمات ورود را بررسی کن (401)", elapsed
        if response.status_code == 403:
            return "این 🟠 بخش اجازه دسترسی نمی‌دهد؛ ممکن است سرویس فعال باشد ولی این مسیر بسته باشد (403)", elapsed
        if response.status_code == 404:
            return "مسیر 🟠 آزمایش پیدا نشد؛ این نتیجه به‌تنهایی خرابی کل سرویس را ثابت نمی‌کند (404)", elapsed
        if response.status_code == 429:
            return "درخواست‌ها 🟠 موقتاً محدود شده‌اند؛ کمی بعد دوباره امتحان کن (429)", elapsed
        if response.status_code >= 500:
            return f"خود 🔴 سرویس خطای داخلی برگرداند (HTTP {response.status_code})", elapsed
        return f"پاسخ 🟠 غیرمنتظره از سرویس (HTTP {response.status_code})", elapsed
    except httpx.TimeoutException:
        return "زمان 🟠 اتصال تمام شد", None
    except Exception as exc:
        return "خطای 🔴 اتصال: " + html_escape(str(exc)[:140]), None

async def diagnostics_text():
    lines = ["<b>آزمایش 🔎 ارتباط با سرویس‌ها</b>", "", "این آزمایش فقط بررسی می‌کند ربات می‌تواند به آدرس سرویس وصل شود؛ موجودی، سهمیه یا امکان انجام همه نوع درخواست را تضمین نمی‌کند.", ""]
    for key in ("apillmfree", "inferway", "kitani", "horde"):
        label = "AI Horde" if key == "horde" else PROVIDERS[key]["label"]
        state, ms = await check_service_connection(key)
        timing = f" · {ms} ms" if ms is not None else ""
        lines.append(f"{label}: {state}{timing}")
    lines.extend(["", "این تست اتصال API را می‌سنجد؛ موجودی مالی را بررسی نمی‌کند."])
    return "\n".join(lines)

def main_menu(user_id=None, lang="fa"):
    is_en = (lang == "en")
    buttons = [
        [
            InlineKeyboardButton("💬 Text Chat" if is_en else "گفت‌وگوی 💬 متنی", callback_data="text"),
            InlineKeyboardButton("🖼 Image Studio" if is_en else "ساخت 🖼 تصویر", callback_data="image"),
        ],
        [
            InlineKeyboardButton("👑 Subscription & Usage Credits" if is_en else "اشتراک و سهمیه روزانه 👑 Drn", callback_data="subscriptions"),
        ],
        [InlineKeyboardButton("📜 Terms & Privacy" if is_en else "قوانین 📜 و حریم خصوصی", callback_data="terms")],
        [
            InlineKeyboardButton("🛟 Support" if is_en else "پشتیبانی 🛟", callback_data="support"),
            InlineKeyboardButton("🌐 🇮🇷/🇬🇧 Language" if is_en else "🌐 🇮🇷/🇬🇧 تغییر زبان", callback_data="lang_menu"),
        ],
    ]
    buttons = [row for row in buttons if row]
    if user_id == ADMIN_ID:
        buttons.append([InlineKeyboardButton("🔐 Admin Panel" if is_en else "پنل 🔐 مدیریت", callback_data="admin_login")])
    return InlineKeyboardMarkup(buttons)

def new_chat_button(lang):
    return InlineKeyboardButton("🗑 Reset chat (clear memory)" if lang == "en" else "🗑 پاک کردن گفت‌وگو و شروع از اول", callback_data="chat:new")

def text_tier_keyboard(user_id=None, lang="fa"):

    is_en = (lang == "en")
    paid_label = "👑 Subscription" if is_en else "اشتراکی 👑"
    if user_id is not None:
        unlocked, _, _ = _paid_text_unlock_status(user_id)
        if not unlocked:
            paid_label = "🔒 Go / higher required" if is_en else "🔒 نیاز به اشتراک Go یا بالاتر"
    rows = [[
        InlineKeyboardButton("🆓 Free" if is_en else "رایگان 🆓", callback_data="text:tier:free"),
        InlineKeyboardButton(paid_label, callback_data="text:tier:paid"),
    ]]
    if user_id is not None:
        rows.extend(text_feature_control_rows(user_id, lang))
    rows.extend([
        [new_chat_button(lang)],
        [InlineKeyboardButton("🏠 Main Menu" if is_en else "منوی 🏠 اصلی", callback_data="home")],
    ])
    return InlineKeyboardMarkup(rows)

KAYA_FIXED_MODELS = [('openai/gpt-5-nano', '۱) GPT-5 Nano · Go'), ('deepseek/deepseek-v4.1-flash-1214', '۲) DeepSeek V4.1 Flash 1214 · Go'), ('openai/gpt-6-luna', '۳) ChatGPT 6 Luna · Plus'), ('anthropic/claude-haiku-5.5', '۴) Claude Haiku 5.5 · Plus'), ('deepseek/deepseek-v4.1-flash-1017', '۵) DeepSeek V4.1 Flash 1017 · Plus'), ('anthropic/claude-sonnet-5.6', '۶) Claude Sonnet 5.6 · Pro'), ('openai/gpt-6.3-astra', '۷) ChatGPT 6.3 Astra · Pro'), ('anthropic/claude-fable-5.2', '۸) Claude Fable 5.2 · Pro')]
KAYA_FIXED_MODELS_EN = [('openai/gpt-5-nano', '1) GPT-5 Nano · Go'), ('deepseek/deepseek-v4.1-flash-1214', '2) DeepSeek V4.1 Flash 1214 · Go'), ('openai/gpt-6-luna', '3) ChatGPT 6 Luna · Plus'), ('anthropic/claude-haiku-5.5', '4) Claude Haiku 5.5 · Plus'), ('deepseek/deepseek-v4.1-flash-1017', '5) DeepSeek V4.1 Flash 1017 · Plus'), ('anthropic/claude-sonnet-5.6', '6) Claude Sonnet 5.6 · Pro'), ('openai/gpt-6.3-astra', '7) ChatGPT 6.3 Astra · Pro'), ('anthropic/claude-fable-5.2', '8) Claude Fable 5.2 · Pro')]
KAYA_GO_TEXT_IDS = {
    "openai/gpt-5-nano",
    "deepseek/deepseek-v4.1-flash-1214",
}
KAYA_PLUS_ONLY_TEXT_IDS = {
    "openai/gpt-6-luna",
    "anthropic/claude-haiku-5.5",
    "deepseek/deepseek-v4.1-flash-1017",
}
KAYA_PLUS_TEXT_IDS = KAYA_GO_TEXT_IDS | KAYA_PLUS_ONLY_TEXT_IDS
# Pro includes all supported premium text models.
KAYA_PRO_ONLY_TEXT_IDS = {
    "anthropic/claude-sonnet-5.6",
    "openai/gpt-6.3-astra",
    "anthropic/claude-fable-5.2",
}
KAYA_PRO_TEXT_IDS = KAYA_PLUS_TEXT_IDS | KAYA_PRO_ONLY_TEXT_IDS
KAYA_ALLOWED_MODEL_IDS = KAYA_PRO_TEXT_IDS

def get_kaya_fixed_models(lang="fa", user_id=None):
    """Return only the eight explicitly approved subscription text models.

    The full provider catalog is synchronized separately for price discovery;
    catalog membership never grants visibility or entitlement.
    """
    return list(KAYA_FIXED_MODELS_EN if lang == "en" else KAYA_FIXED_MODELS)
KAYA_GO_IMAGE_IDS = {"google/gemini-3.1-flash-lite-image"}
KAYA_PLUS_IMAGE_IDS = {"google/gemini-nano-banana-3"}
KAYA_PRO_ONLY_IMAGE_IDS = {"openai/gpt-5.4-image-2"}
KAYA_PRO_IMAGE_IDS = KAYA_GO_IMAGE_IDS | KAYA_PLUS_IMAGE_IDS | KAYA_PRO_ONLY_IMAGE_IDS


def is_web_search_globally_enabled(context=None) -> bool:
    # Global control is configuration-only; administrators no longer have a panel lock.
    return bool(PAID_WEB_SEARCH_ENABLED)

def web_search_status_badge(context=None, user_mode: str = "auto", lang: str = "fa") -> str:
    is_en = (lang == "en")
    if not is_web_search_globally_enabled(context):
        return "🔴 Disabled (Global)" if is_en else "غیرفعال 🔴 (سراسری)"
    if is_en:
        return {
            "auto": "🟢 Active · Smart (Auto)",
            "on": "🟢 Active · Always ON",
            "off": "⚪ OFF by user",
        }.get(user_mode, "🟢 Active · Smart (Auto)")
    return {
        "auto": "فعال 🟢 · هوشمند (خودکار)",
        "on": "فعال 🟢 · همیشه روشن",
        "off": "خاموش ⚪ توسط کاربر",
    }.get(user_mode, "فعال 🟢 · هوشمند (خودکار)")

def vip_promo_banner(mode: str = "text", web_search_mode: str = "auto", badge: str | None = None, lang: str = "fa") -> str:
    if lang == "en":
        ws_label = badge or {"auto": "Smart (Auto)", "on": "Always ON", "off": "OFF"}.get(web_search_mode, "Smart (Auto)")
        if mode == "image":
            return (
                f"🌟 <b>VIP Image Perks (v{BOT_VERSION})</b>\\n\\n"
                "• GO: Gemini 3.1 Flash Lite Image\\n• PLUS: + Nano Banana 3\\n• PRO: + GPT-5.4 Image 2\\n"
                "• 🎨 Image generation & editing\\n"
                "• Image generation is included in your plan’s daily image quota."
            )
        return (
            f"🌟 <b>VIP Text Perks (v{BOT_VERSION})</b>\\n\\n"
            "• Go: GPT-5 Nano & DeepSeek V4.1 Flash 1214\\n"
            "• Plus: + GPT-6 Luna, Claude Haiku 5.5 & DeepSeek V4.1 Flash 1017\\n"
            "• Pro: + Sonnet 5.6, GPT-6.3 Astra & Fable 5.2\\n"
            "• 🛡️ Subscription-based rolling usage credits; no per-request wallet debit\\n"
            f"• 🔎 Web search (VIP text): <b>{ws_label}</b>"
        )
    ws_label = badge or {"auto": "هوشمند (خودکار)", "on": "همیشه روشن", "off": "خاموش"}.get(web_search_mode, "هوشمند (خودکار)")
    if mode == "image":
        return (
            f"<b>امکانات 🌟 ویژه VIP تصویر (نسخه {BOT_VERSION})</b>\\n\\n"
            "• GO: Gemini 3.1 Flash Lite Image\\n• PLUS: + Nano Banana 3\\n• PRO: + GPT-5.4 Image 2\\n"
            "• 🎨 تولید و ویرایش تصویر\\n"
            "• تولید تصویر از سهمیه روزانه تصویر پلن انجام می‌شود."
        )
    return (
        f"<b>امکانات 🌟 ویژه VIP متن (نسخه {BOT_VERSION})</b>\\n\\n"
        "• Go: GPT-5 Nano و DeepSeek V4.1 Flash 1214\\n"
        "• Plus: + GPT-6 Luna، Claude Haiku 5.5 و DeepSeek V4.1 Flash 1017\\n"
        "• Pro: + Sonnet 5.6، GPT-6.3 Astra و Fable 5.2\\n"
        "• 🛡️ مصرف از سهمیه روزانه اشتراک؛ بدون کسر کیف پول\\n"
        f"• 🔎 جست‌وجوی وب (فقط متن VIP): <b>{ws_label}</b>"
    )

KAYA_TEXT_MODEL_DESCRIPTIONS = {
    "openai/gpt-6-luna": "مدل سریع و روزمره ChatGPT 6 Luna؛ از اشتراک Plus به بالا فعال است.",
    "anthropic/claude-haiku-5.5": "Claude Haiku 5.5؛ مدل سریع و سبک برای پاسخ‌گویی روزمره؛ از اشتراک Plus به بالا فعال است.",
    "deepseek/deepseek-v4.1-flash-1017": "DeepSeek V4.1 Flash 1017؛ مدل فوق‌سریع ⚡ و به‌صرفه برای تولید محتوا، پاسخ‌گویی روزمره و کارهای پرتکرار.",
    "anthropic/claude-sonnet-5.6": "استدلال 🧠 قوی، کمک کدنویسی، نگارش بلند و پیروی دقیق از دستور؛ مناسب کار حرفه‌ای و متن‌های ساخت‌یافته.",
    "openai/gpt-6.3-astra": "پرچم‌دار 🎯 تحلیل، استدلال چندمرحله‌ای، معماری نرم‌افزار و نگارش دقیق؛ بهترین گزینه برای کارهای حساس و تجاری.",
    "anthropic/claude-fable-5.2": "Claude Fable 5.2؛ مدل پیشرفته برای تحلیل و نگارش حرفه‌ای؛ از اشتراک Pro به بالا فعال است.",
}

KAYA_TEXT_MODEL_DESCRIPTIONS.update({'openai/gpt-5-nano': 'GPT-5 Nano؛ مدل سریع و اقتصادی برای کارهای روزمره؛ ویژه Go و بالاتر.', 'deepseek/deepseek-v4.1-flash-1214': 'DeepSeek V4.1 Flash 1214؛ مدل سریع و اقتصادی؛ ویژه Go و بالاتر.'})

KAYA_IMAGE_MODEL_DESCRIPTIONS_EN = {
    "⚡ Gemini 3.1 Flash Lite Image · GO": "The lowest-cost paid image model; included in Go and higher.",
    "🍌 Nano Banana 3 · PLUS": "Advanced image generation and editing; included in Plus and higher.",
    "🎨 GPT-5.4 Image 2 · PRO": "Premium image generation model included in Pro.",
}

KAYA_IMAGE_MODEL_DESCRIPTIONS_EN.update({'🎨 GPT-5.4 Image 2 · Pro': 'GPT-5.4 Image 2 image generation; included in Pro.'})

KAYA_TEXT_MODEL_DESCRIPTIONS_EN = {
    "openai/gpt-6-luna": "Fast everyday ChatGPT 6 Luna model; included in Plus and higher.",
    "anthropic/claude-haiku-5.5": "Claude Haiku 5.5: fast, lightweight everyday assistance; included in Plus and higher.",
    "deepseek/deepseek-v4.1-flash-1017": "DeepSeek V4.1 Flash 1017: ⚡ fast and economical for content creation, daily chat and high-volume tasks.",
    "anthropic/claude-sonnet-5.6": "🧠 Strong reasoning, coding help, long-context writing and careful instruction following.",
    "openai/gpt-6.3-astra": "🎯 Flagship model for deep analysis, multi-step reasoning, software architecture & accurate writing.",
    "anthropic/claude-fable-5.2": "Claude Fable 5.2: advanced analysis and professional writing; included in Pro and higher.",
}

KAYA_TEXT_MODEL_DESCRIPTIONS_EN.update({'openai/gpt-5-nano': 'GPT-5 Nano: fast, economical everyday model; included in Go and higher.', 'deepseek/deepseek-v4.1-flash-1214': 'DeepSeek V4.1 Flash 1214: fast, economical model; included in Go and higher.'})

KAYA_IMAGE_MODEL_DESCRIPTIONS = {
    "⚡ Gemini 3.1 Flash Lite Image · GO": "ارزان‌ترین مدل پولی تولید تصویر؛ در اشتراک GO و بالاتر فعال است.",
    "🍌 Nano Banana 3 · PLUS": "مدل پیشرفته تولید و ویرایش تصویر؛ در اشتراک PLUS و بالاتر فعال است.",
    "🎨 GPT-5.4 Image 2 · PRO": "مدل ممتاز تولید تصویر؛ ویژه اشتراک PRO.",
}

KAYA_IMAGE_MODEL_DESCRIPTIONS.update({'🎨 GPT-5.4 Image 2 · Pro': 'مدل تصویر GPT-5.4 Image 2؛ ویژه اشتراک Pro.'})

def text_feature_control_rows(user_id, lang="fa"):
    """Plan-aware feature controls shared by Telegram text-model menus."""
    plan = current_subscription_plan(int(user_id))
    is_en = lang == "en"
    rows = []
    paid_text_tier = plan in ("go", "plus", "pro")
    if paid_text_tier:
        selected = selected_model(user_id, "kaya")
        model_ready = selected not in KAYA_ALLOWED_MODEL_IDS or subscription_model_allowed(user_id, selected, "text")
        if model_ready:
            thinking = _drn_paid_feature_state_from_user(user_id, "thinking")
            ws = subscription_web_search_enabled(user_id)
            rows.append([
                InlineKeyboardButton(("🧠 Thinking: ON" if thinking else "🧠 Thinking: OFF") if is_en else ("🧠 حالت تفکر: روشن" if thinking else "🧠 حالت تفکر: خاموش"), callback_data="paid_thinking:toggle"),
                InlineKeyboardButton(("🌐 Web Search: ON" if ws else "🌐 Web Search: OFF") if is_en else ("🌐 وب‌سرچ: روشن" if ws else "🌐 وب‌سرچ: خاموش"), callback_data="paid_ws:toggle"),
            ])
        else:
            rows.append([InlineKeyboardButton("🔒 Select a model available on your plan" if is_en else "🔒 ابتدا یک مدل مجاز پلن خود را انتخاب کن", callback_data="subscriptions")])
    else:
        rows.append([InlineKeyboardButton("🔒 Web Search · GO+" if is_en else "🔒 وب‌سرچ · ویژه GO به بالا", callback_data="subscriptions")])
        rows.append([InlineKeyboardButton("🔒 Thinking · GO+" if is_en else "🔒 حالت تفکر · ویژه GO به بالا", callback_data="subscriptions")])

    if plan in ("plus", "pro"):
        nsfw_locked = subscription_nsfw_locked(user_id, "text")
        rows.append([InlineKeyboardButton(
            ("🔞 NSFW lock: ON" if nsfw_locked else "🔓 NSFW lock: OFF") if is_en else
            ("🔞 قفل NSFW: روشن" if nsfw_locked else "🔓 قفل NSFW: خاموش"),
            callback_data="nsfw:text:toggle"
        )])
    else:
        rows.append([InlineKeyboardButton("🔒 NSFW settings · PLUS+" if is_en else "🔒 تنظیمات NSFW · ویژه PLUS به بالا", callback_data="subscriptions")])
    return rows


def _drn_paid_feature_state_from_user(user_id, feature):
    try:
        with db() as c:
            row = c.execute(
                "SELECT enabled FROM paid_feature_settings WHERE user_id=? AND feature=?",
                (int(user_id), str(feature))
            ).fetchone()
        return bool(row and int(row[0] or 0))
    except Exception:
        logging.getLogger("drn").exception("Failed to read paid feature setting")
        return False

def _drn_set_paid_feature_state(user_id, feature, enabled):
    with db() as c:
        c.execute("""INSERT INTO paid_feature_settings(user_id,feature,enabled,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(user_id,feature) DO UPDATE SET
            enabled=excluded.enabled, updated_at=excluded.updated_at""",
            (int(user_id), str(feature), int(bool(enabled)), datetime.now(timezone.utc).isoformat()))
    return bool(enabled)

def kaya_fixed_model_keyboard(user_id, ws_mode: str = "auto", lang="fa", page: int = 0):
    is_en = (lang == "en")
    current = selected_model(user_id, "kaya")
    rows = []
    models_ui = get_kaya_fixed_models(lang, user_id=user_id)
    plan = current_subscription_plan(user_id)
    page_size = 10
    page = max(0, min(int(page), max(0, (len(models_ui)-1)//page_size)))
    start = page * page_size
    for idx, (model_id, label) in enumerate(models_ui[start:start+page_size], start):
        required_plan = subscription_model_required_plan(model_id, "text")
        required = required_plan.upper() if required_plan == "pro" else required_plan.title()
        tier_rank = {"free": 0, "go": 1, "plus": 2, "pro": 3, }
        locked = " 🔒" if tier_rank.get(plan, 0) < tier_rank.get(required_plan, 2) else ""
        mark = " ✓" if current == model_id else ""
        if model_id in KAYA_PLUS_TEXT_IDS or model_id in KAYA_PRO_TEXT_IDS:
            label = label + (f" · {required}" if "· " not in label[-12:] else "")
        label = label + locked + mark
        cb_prefix = "kaya_model_en:" if is_en else "kaya_model:"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"{cb_prefix}{idx}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ قبلی" if not is_en else "⬅️ Previous", callback_data=f"kaya_model_page:{page-1}"))
    if start + page_size < len(models_ui):
        nav.append(InlineKeyboardButton("بعدی ➡️" if not is_en else "Next ➡️", callback_data=f"kaya_model_page:{page+1}"))
    if nav:
        rows.append(nav)
    rows.extend(text_feature_control_rows(user_id, lang))
    rows.append([
        InlineKeyboardButton("↩️ Back" if is_en else "↩️ بازگشت", callback_data="text"),
        InlineKeyboardButton("🏠 Main Menu" if is_en else "منوی 🏠 اصلی", callback_data="home"),
    ])
    rows.append([new_chat_button(lang)])
    return InlineKeyboardMarkup(rows)

def provider_menu(user_id=None, tier=None, lang="fa"):
    is_en = (lang == "en")
    buttons = []
    current = selected_provider(user_id) if user_id is not None else ""
    free_providers = {"inferway", "horde", "apillmfree", "kitani"}
    paid_providers = {"kaya"}
    allowed = free_providers if tier == "free" else paid_providers if tier == "paid" else set(PROVIDERS)

    for key, item in PROVIDERS.items():
        if key not in allowed:
            continue
        suffix = " ✓" if key == current else ""
        buttons.append([
            InlineKeyboardButton(item["label"] + suffix, callback_data=f"provider:{key}")
        ])
    buttons.append([InlineKeyboardButton("↩️ Back" if is_en else "↩️ بازگشت", callback_data="home" if tier == "paid" else "text")])
    if tier != "paid":
        buttons.append([InlineKeyboardButton("🏠 Main Menu" if is_en else "منوی 🏠 اصلی", callback_data="home")])
    return InlineKeyboardMarkup(buttons)

def headers_for(provider):
    headers = {"Content-Type": "application/json"}
    key = PROVIDERS[provider]["key"]
    # API LLM Free is designed to work without an API key.
    if provider != "apillmfree" and key:
        headers["Authorization"] = f"Bearer {key}"
    elif provider == "apillmfree" and key:
        headers["Authorization"] = f"Bearer {key}"
    return headers

def parse_error(resp):
    try:
        data = resp.json()
        return str(data.get("error", data) if isinstance(data, dict) else data)[:700]
    except Exception:
        return (resp.text or f"HTTP {resp.status_code}")[:700]


_WEB_TRIGGER_RE = re.compile(
    r"(آخرین|جدید|امروز|اخبار|قیمت|نرخ|دلار|طلا|بورس|مسابقه|نتیجه|برنده|آب\s*و\s*هوا|هواشناسی|"
    r"وضعیت\s*الان|الان\s*چند|تاریخ\s*انتشار|نسخه\s*جدید|جستجو|سرچ|منبع|لینک|"
    r"latest|news|today|current|price|weather|release|search|web|2025|2026)",
    re.I,
)

def should_use_paid_web_search(prompt: str, context_data: dict | None = None) -> bool:
    user_id = None
    if isinstance(context_data, dict):
        user_id = context_data.get("_user_id")
    if user_id is not None and not subscription_web_search_enabled(int(user_id)):
        return False
    if not PAID_WEB_SEARCH_ENABLED:
        return False
    if context_data and context_data.get("paid_web_search_mode") == "off":
        return False
    if context_data and context_data.get("paid_web_search_mode") == "on":
        return True
    p = (prompt or "").strip()
    if not p:
        return False
    return bool(_WEB_TRIGGER_RE.search(p))

def _strip_html_tags(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = txt.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&#x27;", "'")
    return re.sub(r"\s+", " ", txt).strip()

async def perform_paid_web_search(query: str, max_results: int = PAID_WEB_SEARCH_MAX_RESULTS) -> list[dict]:
    q = (query or "").strip()[:300]
    if not q:
        return []
    results: list[dict] = []
    timeout = httpx.Timeout(PAID_WEB_SEARCH_TIMEOUT, connect=6.0)
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; DrnAI-WebSearch/1.0)",
        "Accept": "text/html,application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get("https://html.duckduckgo.com/html/", params={"q": q}, headers=headers)
            if r.status_code == 200 and r.text:
                blocks = re.findall(r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, flags=re.S)
                snippets = re.findall(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>', r.text, flags=re.S)
                for idx, (href, title_html) in enumerate(blocks[:max_results]):
                    url = href
                    m = re.search(r"[?&]uddg=([^&]+)", href)
                    if m:
                        from urllib.parse import unquote
                        url = unquote(m.group(1))
                    title = _strip_html_tags(title_html)[:160]
                    snip = _strip_html_tags(snippets[idx])[:320] if idx < len(snippets) else ""
                    if title and url.startswith("http"):
                        results.append({"title": title, "url": url, "snippet": snip})
    except Exception:
        pass
    if results:
        return results
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get("https://api.duckduckgo.com/", params={"q": q, "format": "json", "no_html": "1", "skip_disambig": "1"}, headers=headers)
            if r.status_code == 200:
                data = r.json()
                if data.get("AbstractText"):
                    results.append({
                        "title": str(data.get("Heading") or q)[:160],
                        "url": str(data.get("AbstractURL") or "https://duckduckgo.com"),
                        "snippet": str(data.get("AbstractText"))[:320],
                    })
                for topic in (data.get("RelatedTopics") or [])[:max_results]:
                    if isinstance(topic, dict) and topic.get("Text") and topic.get("FirstURL"):
                        results.append({
                            "title": str(topic.get("Text"))[:120],
                            "url": str(topic.get("FirstURL")),
                            "snippet": str(topic.get("Text"))[:300],
                        })
    except Exception:
        pass
    return results[:max_results]

def build_web_search_context_message(query: str, hits: list[dict]) -> dict:
    lines = [
        f"نتایج جست‌وجوی زنده وب برای: «{query}»",
        "از این نتایج برای پاسخ دقیق و به‌روز استفاده کن و در صورت امکان منبع را ذکر کن. اگر نتیجه‌ای نامرتبط بود، آن را نادیده بگیر:",
    ]
    for i, h in enumerate(hits, 1):
        lines.append(f"{i}. {h['title']}\n   URL: {h['url']}\n   خلاصه: {h['snippet']}")
    return {"role": "system", "content": "\n".join(lines)}

async def chat_completion(provider, messages, model=None, user_id=None, max_tokens=None):
    cfg = PROVIDERS[provider]
    if provider == "kaya":
        if not cfg["key"]:
            raise RuntimeError("کلید اصلی KayaAI در فایل .env مدیر تنظیم نشده است.")
    elif provider != "apillmfree" and not cfg["key"]:
        raise RuntimeError(f"کلید {cfg['label']} در فایل .env تنظیم نشده است.")
    model = model or cfg["model"]
    stream_callback = STREAM_DELTA_CALLBACK.get()
    cancel_event = STREAM_CANCEL_EVENT.get()
    # KayaAI can attach a final NSFW flag to usage metadata, so keep its output
    # buffered for locked accounts until that authoritative flag is checked.
    nsfw_locked = bool(user_id is not None and subscription_nsfw_locked(user_id, "text"))
    if stream_callback is not None and provider == "kaya" and nsfw_locked:
        stream_callback = None
    streaming = stream_callback is not None
    if cancel_event is not None and cancel_event.is_set():
        return "", {
            "_streamed": True,
            "_stream_cancelled": True,
            "_stream_output_delivered": False,
            "_finish_reason": "cancelled",
        }, model, {}
    payload = {"model": model, "messages": messages, "temperature": 0.7, "stream": streaming}
    if streaming and provider == "kaya":
        # KayaAI usage is needed for exact paid settlement; other providers do not
        # participate in wallet billing and may not implement stream_options.
        payload["stream_options"] = {"include_usage": True}
    if provider == "kaya" and max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    timeout = httpx.Timeout(AI_RESPONSE_TIMEOUT_SECONDS, connect=20.0)
    request_started = time.perf_counter()
    if streaming:
        answer_parts = []
        usage = {}
        response_id = None
        returned_model = model
        finish_reason = None
        headers = {}
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST", cfg["base"] + "/chat/completions",
                    headers=headers_for(provider), json=payload,
                ) as resp:
                    headers = resp.headers
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        try:
                            error_payload = json.loads(body.decode("utf-8", "replace"))
                        except (TypeError, ValueError):
                            error_payload = body.decode("utf-8", "replace")
                        if isinstance(error_payload, dict):
                            detail = error_payload.get("error") or error_payload.get("detail") or error_payload
                        else:
                            detail = error_payload
                        raise RuntimeError(f"HTTP {resp.status_code}: {str(detail)[:700]}")
                    line_iterator = resp.aiter_lines().__aiter__()
                    while True:
                        next_line_task = asyncio.create_task(line_iterator.__anext__())
                        cancel_wait_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
                        wait_tasks = {next_line_task}
                        if cancel_wait_task is not None:
                            wait_tasks.add(cancel_wait_task)
                        done, _pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
                        if cancel_wait_task is not None and cancel_wait_task in done and cancel_event.is_set():
                            next_line_task.cancel()
                            await asyncio.gather(next_line_task, return_exceptions=True)
                            break
                        if cancel_wait_task is not None:
                            cancel_wait_task.cancel()
                            await asyncio.gather(cancel_wait_task, return_exceptions=True)
                        try:
                            line = next_line_task.result()
                        except StopAsyncIteration:
                            break
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        if chunk.get("id"):
                            response_id = chunk["id"]
                        if chunk.get("model"):
                            returned_model = chunk["model"]
                        if isinstance(chunk.get("usage"), dict):
                            usage.update(chunk["usage"])
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
                        delta = choice.get("delta") or {}
                        content = delta.get("content") if isinstance(delta, dict) else None
                        if isinstance(content, list):
                            content = "".join(
                                str(part.get("text") or part.get("content") or "")
                                for part in content if isinstance(part, dict)
                            )
                        if isinstance(content, str) and content:
                            answer_parts.append(content)
                            candidate_text = "".join(answer_parts)
                            if nsfw_locked and nsfw_text_detected(candidate_text):
                                usage["_stream_nsfw_blocked"] = True
                                if cancel_event is not None:
                                    cancel_event.set()
                                break
                            STREAM_DELTA_EMITTED.set(True)
                            result = stream_callback(content)
                            if asyncio.iscoroutine(result):
                                await result
        except asyncio.CancelledError:
            # The API layer signals cancellation through cancel_event; task cancellation is
            # treated as an interrupted provider stream and never triggers a second provider.
            if not answer_parts:
                raise
            usage["_stream_interrupted"] = True
        except Exception as exc:
            if not answer_parts:
                raise
            # Once text has reached the client, failover would duplicate or contradict it.
            usage["_stream_interrupted"] = True
            usage["_stream_error_type"] = type(exc).__name__
            PERF_LOG.warning(
                "provider_stream_interrupted trace=%s provider=%s model=%s emitted_chars=%d error_type=%s",
                REQUEST_TRACE_ID.get(), provider, returned_model, sum(map(len, answer_parts)), type(exc).__name__,
            )
        answer = "".join(answer_parts)
        usage["_streamed"] = True
        usage["_stream_cancelled"] = bool(cancel_event is not None and cancel_event.is_set())
        usage["_stream_output_delivered"] = bool(answer)
        usage["_finish_reason"] = finish_reason or ("cancelled" if usage["_stream_cancelled"] else "interrupted" if usage.get("_stream_interrupted") else None)
        if response_id:
            usage["_response_id"] = response_id
        PERF_LOG.info(
            "provider_stream_finished trace=%s provider=%s model=%s elapsed_ms=%d chars=%d prompt_tokens=%s completion_tokens=%s cancelled=%s interrupted=%s",
            REQUEST_TRACE_ID.get(), provider, returned_model,
            int((time.perf_counter() - request_started) * 1000), len(answer),
            usage.get("prompt_tokens", usage.get("input_tokens", "-")),
            usage.get("completion_tokens", usage.get("output_tokens", "-")),
            usage["_stream_cancelled"], bool(usage.get("_stream_interrupted")),
        )
        if not answer and not usage and not usage.get("_stream_cancelled"):
            raise RuntimeError("سرویس مدل پاسخ خالی برگرداند.")
        return answer, usage, returned_model, headers

    payload["stream"] = False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if cancel_event is None:
                resp = await client.post(cfg["base"] + "/chat/completions",
                                         headers=headers_for(provider), json=payload)
            else:
                request_task = asyncio.create_task(client.post(
                    cfg["base"] + "/chat/completions",
                    headers=headers_for(provider), json=payload,
                ))
                cancel_task = asyncio.create_task(cancel_event.wait())
                done, _pending = await asyncio.wait(
                    {request_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if cancel_task in done and cancel_event.is_set():
                    request_task.cancel()
                    await asyncio.gather(request_task, return_exceptions=True)
                    return "", {
                        "_streamed": True,
                        "_stream_cancelled": True,
                        "_stream_output_delivered": False,
                        "_finish_reason": "cancelled",
                    }, model, {}
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
                resp = request_task.result()
    except Exception as exc:
        PERF_LOG.warning(
            "provider_request_failed trace=%s provider=%s model=%s elapsed_ms=%d error_type=%s",
            REQUEST_TRACE_ID.get(), provider, model,
            int((time.perf_counter() - request_started) * 1000), type(exc).__name__,
        )
        raise
    elapsed_ms = int((time.perf_counter() - request_started) * 1000)
    if resp.status_code >= 400:
        PERF_LOG.warning(
            "provider_http_error trace=%s provider=%s model=%s status=%d elapsed_ms=%d",
            REQUEST_TRACE_ID.get(), provider, model, resp.status_code, elapsed_ms,
        )
        raise RuntimeError(f"HTTP {resp.status_code}: {parse_error(resp)}")
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        detail = data.get("error") or data.get("message") or data
        PERF_LOG.warning(
            "provider_empty_choices trace=%s provider=%s model=%s elapsed_ms=%d",
            REQUEST_TRACE_ID.get(), provider, model, elapsed_ms,
        )
        raise RuntimeError("پاسخ سرویس مدل پولی فاقد choices است: " + json.dumps(detail, ensure_ascii=False)[:700])
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    answer = message.get("content") or choice.get("text") or data.get("output_text") or ""
    if isinstance(answer, list):
        answer = "\\n".join(
            str(x.get("text", x.get("content", x))) if isinstance(x, dict) else str(x)
            for x in answer
        )
    usage = dict(data.get("usage") or {})
    if data.get("id"):
        usage["_response_id"] = data.get("id")
    usage["_finish_reason"] = choices[0].get("finish_reason")
    model = data.get("model") or model
    answer = str(answer).strip()
    if not answer:
        finish = choice.get("finish_reason")
        refusal = message.get("refusal") if isinstance(message, dict) else None
        detail = f" finish_reason={finish}" if finish else ""
        if refusal:
            detail += f" refusal={str(refusal)[:200]}"
        PERF_LOG.warning(
            "provider_empty_answer trace=%s provider=%s model=%s elapsed_ms=%d finish_reason=%s",
            REQUEST_TRACE_ID.get(), provider, model, elapsed_ms, finish or "-",
        )
        raise RuntimeError("سرویس مدل پولی پاسخ متنی خالی برگرداند؛" + detail + " لطفاً مدل دیگری را انتخاب کن یا اتصال KayaAI را بررسی کن.")
    PERF_LOG.info(
        "provider_response trace=%s provider=%s model=%s elapsed_ms=%d prompt_tokens=%s completion_tokens=%s finish_reason=%s",
        REQUEST_TRACE_ID.get(), provider, model, elapsed_ms,
        usage.get("prompt_tokens", usage.get("input_tokens", "-")),
        usage.get("completion_tokens", usage.get("output_tokens", "-")),
        usage.get("_finish_reason") or "-",
    )
    return answer, usage, model, resp.headers

async def inferway_status():
    if not INFERWAY_API_KEY:
        return "وضعیت 🟡 اعتبار Inferway: کلید تنظیم نشده است."
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get("https://api.inferway.ai/v1/billing",
                             headers={"Authorization": f"Bearer {INFERWAY_API_KEY}"})
    if r.status_code == 401:
        return "وضعیت 🟡 Billing Inferway: قابل دریافت نیست (401).\nاین خطا فقط مربوط به نمایش اعتبار است؛ اگر گفت‌وگوی متنی موفق است، اتصال Chat API سالم محسوب می‌شود."
    if r.status_code == 403:
        return "وضعیت 🟡 Billing Inferway: کلید به این بخش دسترسی ندارد (403). گفت‌وگوی متنی جداگانه بررسی می‌شود."
    if r.status_code >= 400:
        return f"وضعیت 🟡 Billing Inferway: خطای HTTP {r.status_code}."
    try:
        compact = json.dumps(r.json(), ensure_ascii=False)
        return "وضعیت 🟢 Billing Inferway: پاسخ دریافت شد.\\n" + html_escape(compact[:500])
    except Exception:
        return "وضعیت 🟢 Billing Inferway: پاسخ دریافت شد."

def find_numeric_field(obj, names):
    """Find a numeric field by normalized key; returns first match."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            normalized = re.sub(r"[^a-z]", "", str(key).lower())
            if normalized in names and isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        for value in obj.values():
            found = find_numeric_field(value, names)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = find_numeric_field(value, names)
            if found is not None:
                return found
    return None

async def inferway_low_balance_warning():
    """Warn only when the billing payload exposes a usable remaining/total pair or percent."""
    if not INFERWAY_API_KEY:
        return None
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get("https://api.inferway.ai/v1/billing",
                             headers={"Authorization": f"Bearer {INFERWAY_API_KEY}"})
    if r.status_code >= 400:
        return None
    data = r.json()
    percent = find_numeric_field(data, {"remainingpercent", "balancepercent", "creditpercent"})
    if percent is None:
        remaining = find_numeric_field(data, {"remaining", "balance", "availablecredits", "remainingcredits"})
        total = find_numeric_field(data, {"total", "quota", "creditlimit", "totalcredits", "allocated"})
        if remaining is not None and total is not None and total > 0:
            percent = (remaining / total) * 100
    if percent is not None and 0 <= percent <= ALERT_THRESHOLD_PERCENT:
        return f"موجودی ⚠️ Inferway حدود {percent:.1f}% باقی مانده است (آستانه هشدار {ALERT_THRESHOLD_PERCENT:.0f}%)."
    return None

async def horde_user_status():
    if not HORDE_API_KEY or HORDE_API_KEY == "0000000000":
        return "کلید ناشناس فعال است؛ اعتبار/Kudos شخصی قابل نمایش نیست."
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get("https://aihorde.net/api/v2/find_user",
                             headers={"apikey": HORDE_API_KEY, "Client-Agent": HORDE_CLIENT_AGENT})
    if r.status_code >= 400:
        return f"دریافت Kudos ناموفق: HTTP {r.status_code} — {parse_error(r)}"
    data = r.json()
    records = data.get("records") or {}
    requests = records.get("request") or {}
    active = data.get("active_generations") or {}
    active_image = len(active.get("image", [])) if isinstance(active.get("image", []), list) else 0
    active_text = len(active.get("text", [])) if isinstance(active.get("text", []), list) else 0
    return ("وضعیت حساب AI Horde:\n"
            f"نام کاربری: {html_escape(data.get('username', 'نامشخص'))}\n"
            f"Kudos: {data.get('kudos', 'نامشخص')}\n"
            f"هم‌زمانی مجاز: {data.get('concurrency', 'نامشخص')}\n"
            f"درخواست‌های ثبت‌شده: تصویر {requests.get('image', 'نامشخص')} | متن {requests.get('text', 'نامشخص')}\n"
            f"درخواست‌های فعال: تصویر {active_image} | متن {active_text}\n"
            f"وضعیت حساب: {'محدود/Flagged' if data.get('flagged') else 'عادی'}")

_ERROR_EN = {
    "کلید اصلی KayaAI در فایل .env مدیر تنظیم نشده است.": "The paid service is not configured yet.",
    "در فایل .env تنظیم نشده است.": "is not configured.",
    "تنظیم نشده است.": "is not configured.",
    "پاسخ سرویس فاقد choices است:": "Unexpected response from the service:",
    "بررسی درخواست AI Horde ناموفق بود:": "Could not check the request:",
    "دریافت نتیجه AI Horde ناموفق بود:": "Could not fetch the result:",
    "درخواست تمام شد اما تصویر معتبری برنگشت.": "The request finished without a valid image.",
    "هیچ‌یک از ۷ مدل برتر AI Horde در دسترس نیست.": "None of the top image models is available.",
    "هیچ مدل تصویری در فهرست AI Horde پیدا نشد.": "No image models were found.",
    "شناسه درخواست تصویر از AI Horde دریافت نشد.": "The image request ID was not received.",
    "درخواست تولید تصویر ناموفق شد.": "Image generation failed.",
    "زمان انتظار این نوبت تمام شد": "Waiting time ran out; check /jobs",
    "اطلاعات هزینه این پاسخ دریافت نشد؛ هزینه‌ای کسر نشد و رزرو آزاد شد.": "Cost data was missing; you were not charged.",
    "سرویس پاسخ خالی برگرداند؛ دوباره تلاش کن.": "The service returned an empty answer; please try again.",
    "کلید": "Key", "علت:": "Reason:", "علت نامشخص": "Unknown reason",
}

def localize_error(msg, lang):
    text = str(msg)
    if lang != "en":
        return text
    for fa, en in _ERROR_EN.items():
        text = text.replace(fa, en)
    if re.search("[\u0621-\u06cc]", text):
        head = re.split("[\u0621-\u06cc]", text)[0].strip()
        return (head + " " if head else "") + "The request could not be completed."
    return text

def html_escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

class HordePendingError(TimeoutError):
    def __init__(self, job_id, message):
        super().__init__(message)
        self.job_id = job_id

class HordeFailedError(RuntimeError):
    def __init__(self, job_id, message):
        super().__init__(message)
        self.job_id = job_id

async def horde_check_job(job_id):
    base = "https://aihorde.net/api"
    headers = {"apikey": HORDE_API_KEY, "Client-Agent": HORDE_CLIENT_AGENT}
    async with httpx.AsyncClient(timeout=25) as client:
        check = await client.get(f"{base}/v2/generate/check/{job_id}", headers=headers)
        if check.status_code == 404:
            # AI Horde may permanently forget/expire a waiting prompt. This is
            # terminal, not a transient network failure: callers must close the job.
            try:
                error_payload = check.json()
            except Exception:
                error_payload = {}
            if isinstance(error_payload, dict) and error_payload.get("rc") == "RequestNotFound":
                detail = json.dumps(error_payload, ensure_ascii=False)[:500]
                return {"state": "faulted", "detail": detail, "terminal": True}
        if check.status_code >= 400:
            raise RuntimeError(f"بررسی درخواست AI Horde ناموفق بود: HTTP {check.status_code}: {parse_error(check)}")
        state = check.json()
        if state.get("faulted"):
            return {"state": "faulted", "detail": json.dumps(state, ensure_ascii=False)[:500]}
        if not state.get("done"):
            return {"state": "pending", "waiting": state.get("waiting"),
                    "processing": state.get("processing"), "queue_position": state.get("queue_position"),
                    "wait_time": state.get("wait_time"), "is_possible": state.get("is_possible")}
        result = await client.get(f"{base}/v2/generate/status/{job_id}", headers=headers)
        if result.status_code >= 400:
            raise RuntimeError(f"دریافت نتیجه AI Horde ناموفق بود: HTTP {result.status_code}: {parse_error(result)}")
        data = result.json()
        generations = data.get("generations") or []
        if not generations or not generations[0].get("img"):
            return {"state": "faulted", "detail": "درخواست تمام شد اما تصویر معتبری برنگشت."}
        generation = generations[0]
        safety_flag = any(generation.get(key) is True for key in ("nsfw", "is_nsfw", "adult_content", "safety_blocked", "censored"))
        return {"state": "done", "image": generation["img"], "nsfw": safety_flag}

async def image_generate(prompt: str, model: str = "", user_id=None, chat_id=None, allow_nsfw=False):
    if not HORDE_API_KEY:
        raise RuntimeError("HORDE_API_KEY تنظیم نشده است.")
    base = "https://aihorde.net/api"
    headers = {"apikey": HORDE_API_KEY, "Client-Agent": HORDE_CLIENT_AGENT,
               "Content-Type": "application/json"}
    # The app's automatic image sentinel delegates selection to Horde's live
    # top-seven worker-ranked pool. A concrete ID is used only for explicit
    # Telegram-side model selection.
    if model and model != "drn-auto-free":
        model_ids = [model]
    else:
        top_models = await fetch_horde_image_models()
        model_ids = [item[0] for item in top_models[:7]]
    if not model_ids:
        raise RuntimeError("هیچ‌یک از ۷ مدل برتر AI Horde در دسترس نیست.")
    payload = {
        "prompt": prompt,
        "params": {"sampler_name": "k_euler", "cfg_scale": 7,
                   "steps": 25, "width": 512, "height": 512, "n": 1},
        "nsfw": bool(allow_nsfw),
        "censor_nsfw": not bool(allow_nsfw),
        "models": model_ids,
    }
    timeout = httpx.Timeout(60.0, connect=20.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(base + "/v2/generate/async", headers=headers, json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"AI Horde HTTP {r.status_code}: {parse_error(r)}")
        job = r.json()
        job_id = job.get("id")
        if not job_id:
            raise RuntimeError("شناسه درخواست تصویر از AI Horde دریافت نشد.")
        if user_id is not None and chat_id is not None:
            save_horde_job(job_id, user_id, chat_id, model, prompt)
        deadline = time.monotonic() + HORDE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(max(2, HORDE_POLL_SECONDS))
            state = await horde_check_job(job_id)
            if state["state"] == "faulted":
                detail = state.get("detail", "علت نامشخص")
                finish_horde_job(job_id, "error", detail)
                raise HordeFailedError(job_id, "درخواست تولید تصویر ناموفق شد.\nعلت: " + detail)
            if state["state"] == "done":
                if not allow_nsfw and state.get("nsfw"):
                    finish_horde_job(job_id, "error", "NSFW output flagged by provider")
                    raise HordeFailedError(job_id, "خروجی تصویر توسط نشانگر ایمنی NSFW مسدود شد.")
                return state["image"], job_id
    raise HordePendingError(job_id, "زمان انتظار این نوبت تمام شد، اما درخواست ممکن است هنوز در صف باشد. با دستور /jobs وضعیت را بررسی کن؛ درخواست دوباره ثبت نکن.")

LAST_SITE_DEBUG = ""

def _parse_site_time(value):
    try:
        v = str(value).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(v)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

async def kaya_site_credits(model, started_at, response_id=None, attempts=5, request_type=None):
    """Resolve one unclaimed KayaAI usage row for this request.

    Exact response/request ID wins. Fallback is accepted only when exactly one
    unclaimed row matches model, time window and (when supplied) request type.
    Ambiguous matches are rejected to prevent cross-billing.
    """
    if not KAYA_API_KEY:
        return None
    base = PROVIDERS["kaya"]["base"]
    if base.endswith("/v1"):
        base = base[:-3]
    headers = {"Authorization": f"Bearer {KAYA_API_KEY}"}
    lo = started_at.timestamp() - 120
    global LAST_SITE_DEBUG
    LAST_SITE_DEBUG = "no_response"
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(1.5)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
                r = await client.get(base + "/account/usage", headers=headers,
                                     params={"limit": 100, "offset": 0})
            if r.status_code != 200:
                LAST_SITE_DEBUG = f"usage_http_{r.status_code}"
                continue
            payload = r.json()
            items = ((payload.get("history") or {}).get("items")) or []
        except Exception as exc:
            LAST_SITE_DEBUG = f"usage_error={type(exc).__name__}"
            continue
        with db() as c:
            claimed = {row[0] for row in c.execute("SELECT site_id FROM kaya_billed_ids")}
        candidates = []
        for item in items:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id", item.get("request_id", item.get("requestId", ""))))
            if not sid or sid in claimed:
                continue
            credits = kaya_usage_history_credits(item)
            if credits is None:
                continue
            if not math.isfinite(credits) or credits <= 0:
                continue
            if not kaya_usage_history_is_billable(item):
                continue
            item_model = kaya_usage_history_model(item)
            item_type = str(item.get("requestType", item.get("request_type", item.get("type", "")))).lower()
            if response_id and sid == str(response_id):
                if item_model and not kaya_usage_history_matches_model(item, model):
                    continue
                if request_type and item_type:
                    aliases = {"chat": ("chat", "text", "completion", "completions"),
                               "image": ("image", "generation", "images")}.get(request_type, (request_type,))
                    if not any(alias in item_type for alias in aliases):
                        continue
                return sid, credits
            if not kaya_usage_history_matches_model(item, model):
                continue
            if request_type and item_type:
                aliases = {"chat": ("chat", "text", "completion", "completions"),
                           "image": ("image", "generation", "images")}.get(request_type, (request_type,))
                if not any(alias in item_type for alias in aliases):
                    continue
            created = _parse_site_time(item.get("createdAt", item.get("created_at", item.get("timestamp"))))
            if created is not None and created.timestamp() >= lo:
                candidates.append((sid, credits))
        LAST_SITE_DEBUG = (f"site_items={len(items)} candidates={len(candidates)} "
                           f"request_type={request_type or 'any'}")
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            return None
    return None

def kaya_claim_site_id(site_id, user_id, credits, model):
    with db() as c:
        cur = c.execute("INSERT OR IGNORE INTO kaya_billed_ids(site_id,user_id,credits,model,created_at) VALUES(?,?,?,?,?)",
                        (site_id, user_id, credits, model, datetime.now(timezone.utc).isoformat()))
        return cur.rowcount == 1

def kaya_actual_cost_toman(credits):
    rate = kaya_credit_toman_rate()
    if rate is None:
        return None
    try:
        value = Decimal(str(credits)) * rate
    except Exception:
        return None
    if not value.is_finite() or value <= 0:
        return None
    return float(value)


def kaya_record_image_usage_sample(model, cost_usd, credits, source):
    """Persist a successful exact-model image charge for rolling subscription pricing."""
    canonical = KAYA_PRICING_IMAGE_ALIASES.get(str(model or "").strip(), str(model or "").strip())
    try:
        cost_usd, credits = float(cost_usd), float(credits)
    except (TypeError, ValueError):
        return False
    if canonical not in KAYA_PRICING_IMAGE_IDS or not (math.isfinite(cost_usd) and cost_usd > 0 and math.isfinite(credits) and credits > 0):
        return False
    stamp = datetime.now(timezone.utc).isoformat()
    sample_key = f"runtime:{canonical}:{stamp}:{secrets.token_hex(6)}"
    with db() as c:
        c.execute(
            "INSERT INTO kaya_image_usage_samples(sample_key,model,cost_usd,credits,source,observed_at) VALUES(?,?,?,?,?,?)",
            (sample_key, canonical, cost_usd, credits, str(source or "inline_usd_calibrated")[:80], stamp),
        )
        c.execute(
            "DELETE FROM kaya_image_usage_samples WHERE observed_at < ?",
            ((datetime.now(timezone.utc) - timedelta(days=120)).isoformat(),),
        )
    return True

async def resolve_kaya_charge(user_id, model, usage, started_at, response_id=None):
    """Final text billing uses authoritative per-request KayaAI credits only."""
    site = await kaya_site_credits(model, started_at, response_id, request_type="chat")
    if site:
        cost = kaya_actual_cost_toman(site[1])
        if cost is not None and kaya_claim_site_id(site[0], user_id, site[1], model):
            return toman_to_wallet_tenths(apply_profit(cost)), "site", f"site_credits={site[1]} id={site[0]} actual_cost_toman={cost:.6f}"
    raw = kaya_usage_usd_cost(usage)
    inline_credits = kaya_usd_to_credits(raw)
    inline_cost = kaya_actual_cost_toman(inline_credits) if inline_credits is not None else None
    if inline_cost is not None:
        return toman_to_wallet_tenths(apply_profit(inline_cost)), "usage.cost_usd_x1020", (
            f"usage_cost_usd={raw:.8f}; credits={inline_credits:.6f}; "
            f"actual_cost_toman={inline_cost:.6f}; site_match_failed={LAST_SITE_DEBUG}"
        )
    return None, "none", f"no_authoritative_cost; {LAST_SITE_DEBUG}"


class _KayaDBLock:
    """Cross-process model lock shared by the API and Telegram bot via SQLite."""

    TTL_SECONDS = 900
    WAIT_SECONDS = 180

    def __init__(self, model: str):
        self.model = str(model or "").strip()
        self.owner = secrets.token_urlsafe(18)
        self._renew_task = None
        self._acquired = False

    async def acquire(self):
        if self._acquired:
            return True
        if not self.model:
            raise ValueError("A model name is required for KayaAI billing lock")

        deadline = time.monotonic() + self.WAIT_SECONDS
        while True:
            now = time.time()
            with db() as c:
                c.execute("DELETE FROM kaya_model_locks WHERE expires_at<=?", (now,))
                cur = c.execute(
                    "INSERT OR IGNORE INTO kaya_model_locks(model,owner,expires_at) VALUES(?,?,?)",
                    (self.model, self.owner, now + self.TTL_SECONDS),
                )
            if cur.rowcount == 1:
                self._acquired = True
                self._renew_task = asyncio.create_task(self._renew())
                return True
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for shared KayaAI model lock: {self.model}"
                )
            await asyncio.sleep(0.25)

    def release(self):
        if not self._acquired:
            return
        self._acquired = False
        task = self._renew_task
        self._renew_task = None
        if task:
            task.cancel()
        with db() as c:
            c.execute(
                "DELETE FROM kaya_model_locks WHERE model=? AND owner=?",
                (self.model, self.owner),
            )

    async def _renew(self):
        while True:
            await asyncio.sleep(30)
            with db() as c:
                cur = c.execute(
                    "UPDATE kaya_model_locks SET expires_at=? WHERE model=? AND owner=?",
                    (time.time() + self.TTL_SECONDS, self.model, self.owner),
                )
            if cur.rowcount != 1:
                return

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        task = self._renew_task
        self.release()
        if task:
            try:
                await task
            except asyncio.CancelledError:
                pass
        return False


def kaya_lock(model):
    # Model-level locks are shared by Telegram and Backend processes via SQLite.
    return _KayaDBLock(str(model or ""))

async def kaya_account_total_used():
    if not KAYA_API_KEY:
        return None
    base = PROVIDERS["kaya"]["base"]
    if base.endswith("/v1"):
        base = base[:-3]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
            r = await client.get(base + "/account", headers={"Authorization": f"Bearer {KAYA_API_KEY}"})
        if r.status_code != 200:
            return None
        return float((r.json().get("credits") or {}).get("totalUsed"))
    except Exception:
        return None

async def resolve_kaya_image_charge(user_id, model, usage, before_total=None, after_total=None, started_at=None):
    """Resolve an image charge from exact credits or verified inline USD usage.

    KayaAI's image response reports upstream_inference_cost in USD. Controlled
    probes matched that amount to credits.totalUsed at 1,020 credits/USD.
    When a clean account delta is available it is preferred for this request.
    """
    if started_at is None:
        started_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    response_id = usage.get("_response_id") if isinstance(usage, dict) else None
    raw_usd = kaya_usage_usd_cost(usage)
    site = await kaya_site_credits(model, started_at, response_id, request_type="image")
    if site:
        credits = float(site[1])
        cost = kaya_actual_cost_toman(credits)
        if cost is not None and kaya_claim_site_id(site[0], user_id, credits, model):
            if raw_usd is not None:
                kaya_record_image_usage_sample(model, raw_usd, credits, "matched_usage_history_credits")
            charge = toman_to_wallet_tenths(apply_profit(cost))
            note = f"site_credits={credits:.6f} id={site[0]} actual_cost_toman={cost:.6f}"
            return charge, "usage_history", note, credits, float(cost), str(site[0])

    inline_credits = kaya_usage_history_credits(usage) if isinstance(usage, dict) else None
    if inline_credits is not None:
        cost = kaya_actual_cost_toman(inline_credits)
        if cost is not None:
            if raw_usd is not None:
                kaya_record_image_usage_sample(model, raw_usd, inline_credits, "inline_explicit_credits")
            charge = toman_to_wallet_tenths(apply_profit(cost))
            note = f"inline_explicit_credits={inline_credits:.6f} actual_cost_toman={cost:.6f}"
            return charge, "inline_credits", note, float(inline_credits), float(cost), str(response_id or "")

    if raw_usd is not None:
        credits = kaya_usd_to_credits(raw_usd)
        delta = None
        try:
            if before_total is not None and after_total is not None:
                candidate = float(after_total) - float(before_total)
                if math.isfinite(candidate) and candidate > 0:
                    delta = candidate
        except (TypeError, ValueError):
            delta = None
        source = "inline_usd_x1020_verified"
        if delta is not None:
            ratio = delta / raw_usd
            # Use account delta only when it independently agrees with the
            # calibrated ratio; unrelated concurrent account usage is ignored.
            if abs(ratio - KAYA_CREDITS_PER_USD) <= KAYA_CREDITS_PER_USD * 0.02:
                credits = delta
                source = "inline_usd_plus_account_delta"
        cost = kaya_actual_cost_toman(credits) if credits is not None else None
        if cost is not None:
            kaya_record_image_usage_sample(model, raw_usd, credits, source)
            charge = toman_to_wallet_tenths(apply_profit(cost))
            delta_note = f" account_delta={delta:.6f}" if delta is not None else " account_delta=unavailable"
            note = (f"inline_cost_usd={raw_usd:.8f} credits_per_usd={KAYA_CREDITS_PER_USD:.3f} "
                    f"actual_cost_credits={credits:.6f} actual_cost_toman={cost:.6f}{delta_note}")
            return charge, source, note, float(credits), float(cost), str(response_id or "")

    return None, "none", f"no_authoritative_image_cost; {LAST_SITE_DEBUG}", None, None, str(response_id or "")

def _usage_with_id(data):
    u = dict(data.get("usage") or data.get("usage_metadata") or {})
    if data.get("id"):
        u["_response_id"] = data.get("id")
    for key in ("nsfw", "is_nsfw", "adult_content", "safety_blocked", "moderation", "safety_ratings"):
        if key in data:
            u["_safety_" + key] = data.get(key)
    return u

def kaya_output_flagged_nsfw(usage):
    if not isinstance(usage, dict): return False
    for key in ("nsfw", "is_nsfw", "adult_content", "safety_blocked"):
        if usage.get("_safety_" + key) is True: return True
    moderation = usage.get("_safety_moderation")
    if isinstance(moderation, dict) and any(moderation.get(k) is True for k in ("nsfw", "adult", "adult_content", "sexual", "blocked")):
        return True
    ratings = usage.get("_safety_safety_ratings")
    if isinstance(ratings, list):
        for item in ratings:
            if not isinstance(item, dict): continue
            category = str(item.get("category", "")).upper()
            probability = str(item.get("probability", item.get("severity", ""))).upper()
            if ("SEXUAL" in category or "ADULT" in category) and probability in ("MEDIUM", "HIGH", "VERY_HIGH", "BLOCKED"):
                return True
    return False

async def kaya_image_generate(prompt: str, model: str, allow_nsfw: bool = False):
    if not KAYA_API_KEY:
        raise RuntimeError("KAYA_API_KEY در فایل .env تنظیم نشده است.")
    kaya_base = PROVIDERS["kaya"]["base"]
    base_root = kaya_base[:-3] if kaya_base.endswith("/v1") else kaya_base
    url = base_root + "/images/generations"
    headers = {"Authorization": f"Bearer {KAYA_API_KEY}", "Content-Type": "application/json"}
    execution_model = kaya_image_execution_model(model)
    payload = {"model": execution_model, "prompt": prompt, "aspect_ratio": "1:1", "nsfw": bool(allow_nsfw), "censor_nsfw": not bool(allow_nsfw)}
    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=25.0)) as client:
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code >= 400:
            raise RuntimeError(f"KayaAI Image HTTP {response.status_code}: {parse_error(response)}")
        data = response.json()
    # Accommodate common OpenAI-compatible and Gemini gateway response shapes.
    candidates = data.get("data") or data.get("images") or data.get("output") or []
    if isinstance(candidates, dict):
        candidates = [candidates]
    if isinstance(candidates, list):
        for item in candidates:
            if isinstance(item, str) and item.startswith(("http://", "https://", "data:")):
                return item, _usage_with_id(data)
            if isinstance(item, dict):
                for key in ("url", "image_url", "b64_json", "base64", "image"):
                    value = item.get(key)
                    if isinstance(value, str) and value:
                        image_value = "data:image/png;base64," + value if key in ("b64_json", "base64") else value
                        return image_value, _usage_with_id(data)
    for key in ("url", "image_url", "b64_json", "base64", "image"):
        value = data.get(key)
        if isinstance(value, str) and value:
            image_value = "data:image/png;base64," + value if key in ("b64_json", "base64") else value
            return image_value, _usage_with_id(data)
    raise RuntimeError("پاسخ KayaAI دریافت شد اما آدرس یا داده تصویر در قالب شناخته‌شده نبود: " + json.dumps(data, ensure_ascii=False)[:900])


async def app_pair_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Issue a one-time 8-digit pairing code for the local Android app."""
    uid = int(update.effective_user.id)
    lang = get_user_lang(uid, context)
    code = f"{secrets.randbelow(100_000_000):08d}"
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(minutes=5)).isoformat()
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    with db() as c:
        c.execute("DELETE FROM app_pair_codes WHERE user_id=?", (uid,))
        c.execute("INSERT INTO app_pair_codes(code_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
                  (code_hash, uid, expires, now.isoformat()))
    if lang == "en":
        msg = ("📱 <b>Drn AI Android pairing</b>\n\n"
               f"Your one-time code: <code>{code}</code>\n"
               "Enter it in the Android app within 5 minutes.\n"
               "Do not share this code with anyone.")
    else:
        msg = ("<b>اتصال 📱 اپلیکیشن اندروید Drn AI</b>\n\n"
               f"کد یک‌بارمصرف شما: <code>{code}</code>\n"
               "این کد را حداکثر تا ۵ دقیقه در اپلیکیشن وارد کنید.\n"
               "کد را در اختیار هیچ‌کس قرار ندهید.")
    await update.effective_message.reply_text(msg, parse_mode="HTML")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["mode"] = None
    context.user_data["awaiting_admin_password"] = False
    context.user_data["awaiting_promo_code"] = False
    uid = update.effective_user.id
    if context.args:
        arg = str(context.args[0]).strip()
        if arg.startswith("ref_"):
            try:
                ref_id = int(arg[4:])
                attach_referral(uid, ref_id)
            except ValueError:
                pass
    cur_lang = get_user_lang(uid, context)
    picker_msg = (
        "زبان 🇮🇷 ربات را انتخاب کن / 🇬🇧 Choose bot language:\n\n"
        f"Current: <b>{'فارسی 🇮🇷' if cur_lang == 'fa' else '🇬🇧 English'}</b>"
    )
    await update.message.reply_text(picker_msg, parse_mode="HTML", reply_markup=lang_picker_keyboard())

# Shared input/output lexical moderation. This complements provider-side safety
# metadata and upstream image censoring; it is deliberately fail-closed for clear terms.
NSFW_PROMPT_TERMS = re.compile(
    r"\b(nsfw|nude|nudes|nudity|naked| topless|bottomless|explicit|porn|porno|pornography|hentai|"
    r"sexually explicit|sexual content|erotic|erotica|fetish|genitals|penis|vagina|vulva|"
    r"breasts exposed|nipples?|areola|orgasm|masturbat(?:e|ion)|blowjob|handjob|cum(?:shot)?|"
    r"性交|xxx|adult content)\b"
    r"|\u0646\u0648\u062f|\u0628\u0631\u0647\u0646\u0647|\u0633\u06a9\u0633\u06cc|\u067e\u0648\u0631\u0646"
    r"|\u062c\u0646\u0633\u06cc|\u0627\u0646\u062f\u0627\u0645 \u062c\u0646\u0633\u06cc|"
    r"\u0622\u0645\u06cc\u0632\u0634|\u0627\u0631\u062a\u06cc\u06a9|\u062a\u0648\u0644\u06cc\u062f \u0645\u062d\u062a\u0648\u0627\u06cc \u0628\u0632\u0631\u06af\u0633\u0627\u0644",
    re.I,
)

def nsfw_text_detected(text: str) -> bool:
    return bool(NSFW_PROMPT_TERMS.search(str(text or "")))

def nsfw_control_button(user_id: int, kind="text", lang="fa"):
    """Independent text/image lock toggle; Plus and Pro can change it."""
    kind = "image" if kind == "image" else "text"
    plan = current_subscription_plan(user_id)
    locked = subscription_nsfw_locked(user_id, kind)
    callback = f"nsfw:{kind}:toggle"
    if plan not in ("plus", "pro"):
        label = ("🔒 Image NSFW · Plus+" if kind == "image" else "🔒 Text NSFW · Plus+") if lang == "en" else ("🔒 قفل NSFW تصویر · PLUS+" if kind == "image" else "🔒 قفل NSFW متن · PLUS+")
        return InlineKeyboardButton(label, callback_data="subscriptions")
    if lang == "en":
        section = "Image" if kind == "image" else "Text"
        label = f"{'🔒' if locked else '🔓'} {section} NSFW lock: {'ON' if locked else 'OFF'} · Toggle"
    else:
        section = "تصویر" if kind == "image" else "متن"
        label = f"{'🔒' if locked else '🔓'} قفل NSFW {section}: {'روشن' if locked else 'خاموش'} · تغییر"
    return InlineKeyboardButton(label, callback_data=callback)


def subscription_nsfw_locked(user_id: int, kind="text") -> bool:
    """Fail-closed lock state, stored separately for text and image pipelines."""
    if current_subscription_plan(user_id) not in ("plus", "pro"):
        return True
    column = "nsfw_image_locked" if kind == "image" else "nsfw_text_locked"
    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(subscriptions)").fetchall()}
        if column not in cols:
            return True
        row = c.execute(f"SELECT {column} FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
    return True if not row else bool(row[0])


def normalize_subscription_plan(raw_plan: str | None) -> str:
    """Normalize legacy/unknown stored tiers to the supported four-tier catalog."""
    raw = str(raw_plan or "free").strip().lower()
    return "free" if raw == "max" else raw if raw in ("free", "go", "plus", "pro") else "free"


def current_subscription_plan(user_id: int) -> str:
    if int(user_id) == int(ADMIN_ID):
        return "pro"
    now = datetime.now(timezone.utc).isoformat()
    with db() as c:
        row = c.execute("SELECT plan FROM subscriptions WHERE user_id=? AND expires_at>?", (int(user_id), now)).fetchone()
    return normalize_subscription_plan(str(row[0]) if row else "free")

def subscription_limits(plan: str):
    """Legacy internal price-audit inputs only; not active chat/image enforcement."""
    return {
        "free": (10, 10, 1),
        "go": (30, 30, 3),
        "plus": (50, 50, 5),
        "pro": (150, 150, 15),
    }.get(str(plan or "free").lower(), (10, 10, 1))

def subscription_model_allowed(user_id: int, model: str, kind="text") -> bool:
    plan = current_subscription_plan(user_id)
    if plan == "free":
        return False
    if kind == "text":
        if model in KAYA_GO_TEXT_IDS:
            return plan in ("go", "plus", "pro")
        if model in KAYA_PLUS_ONLY_TEXT_IDS:
            return plan in ("plus", "pro")
        if model in KAYA_PRO_ONLY_TEXT_IDS:
            return plan == "pro"
        return False
    if model in KAYA_GO_IMAGE_IDS:
        return plan in ("go", "plus", "pro")
    if model in KAYA_PLUS_IMAGE_IDS:
        return plan in ("plus", "pro")
    if model in KAYA_PRO_ONLY_IMAGE_IDS:
        return plan == "pro"
    return False


def subscription_model_required_plan(model: str, kind="text") -> str:
    if kind == "text":
        if model in KAYA_PRO_ONLY_TEXT_IDS:
            return "pro"
        if model in KAYA_PLUS_ONLY_TEXT_IDS:
            return "plus"
        if model in KAYA_GO_TEXT_IDS:
            return "go"
    else:
        if model in KAYA_PRO_ONLY_IMAGE_IDS:
            return "pro"
        if model in KAYA_PLUS_IMAGE_IDS:
            return "plus"
        if model in KAYA_GO_IMAGE_IDS:
            return "go"
    return "plus"


def subscription_required_message(model: str, kind="text", lang="fa") -> str:
    required = subscription_model_required_plan(model, kind)
    if lang == "en":
        return (
            "This model requires Pro. Upgrade to Pro to use it."
            if required == "pro" else
            ("This model requires Plus or higher. Upgrade to Plus or Pro to use it." if required == "plus" else "This model requires Go or higher. Upgrade to Go, Plus, or Pro to use it.")
        )
    return (
        "🔒 استفاده از این مدل نیازمند اشتراک Pro است."
        if required == "pro" else
        ("🔒 استفاده از این مدل نیازمند اشتراک Plus است. با خرید پلن Plus یا Pro به آن دسترسی پیدا می‌کنی." if required == "plus" else "🔒 استفاده از این مدل نیازمند اشتراک Go یا بالاتر است.")
    )

async def show_subscription_required(query, model: str, kind="text", lang="fa"):
    required = subscription_model_required_plan(model, kind)
    msg = subscription_required_message(model, kind, lang)
    button = ("ارتقای اشتراک به Pro" if required == "pro" else "ارتقای اشتراک به Plus" if required == "plus" else "خرید اشتراک Go") if lang != "en" else ("Upgrade to Pro" if required == "pro" else "Upgrade to Plus" if required == "plus" else "Upgrade to Go")
    await query.edit_message_text(msg, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton(button, callback_data="subscriptions")],
        [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
    ]))

def _paid_text_unlock_status(user_id):
    plan = current_subscription_plan(user_id)
    return plan in ("go", "plus", "pro"), plan, "subscription_required"

def _paid_image_unlock_status(user_id):
    plan = current_subscription_plan(user_id)
    return plan in ("go", "plus", "pro"), plan, "subscription_required"

USAGE_CREDIT_MONTHLY_LIMITS = {
    "free": 150_000,
    "go": 750_000,
    "plus": 2_500_000,
    "pro": 8_000_000,
}
USAGE_CREDIT_WINDOW_FRACTIONS = {"6h": 0.10, "24h": 0.25, "30d": 1.00}

# Single source of truth for per-plan app and Telegram limits.
SUBSCRIPTION_FILE_DAILY_LIMITS = {"free": 0, "go": 5, "plus": 15, "pro": 35}
SUBSCRIPTION_VOICE_DAILY_LIMITS = {"free": 0, "go": 10, "plus": 30, "pro": 50}
SUBSCRIPTION_FILE_MAX_BYTES = {
    "free": 2 * 1024 * 1024, "go": 5 * 1024 * 1024,
    "plus": 10 * 1024 * 1024, "pro": 20 * 1024 * 1024,
}
SUBSCRIPTION_MEMORY_CHARACTER_LIMITS = {"free": 250, "go": 500, "plus": 750, "pro": 1000}
SUBSCRIPTION_CONTEXT_TOKEN_LIMITS = {
    "free": 16_384, "go": 65_536, "plus": 131_072, "pro": 262_144,
}
SUBSCRIPTION_HISTORY_MESSAGE_LIMITS = {"free": 6, "go": 10, "plus": 14, "pro": 18}

# Conservative fallback weights are used only when a live, synchronized model
# price is unavailable. Otherwise every request uses its own input/output mix
# and the cheapest GO text model as the reference unit.
USAGE_TEXT_FALLBACK_FACTORS = {
    "openai/gpt-5-nano": 1.0,
    "deepseek/deepseek-v4.1-flash-1214": 1.0,
    "openai/gpt-6-luna": 1.6,
    "anthropic/claude-haiku-5.5": 1.6,
    "deepseek/deepseek-v4.1-flash-1017": 1.6,
    "anthropic/claude-sonnet-5.6": 3.0,
    "openai/gpt-6.3-astra": 3.0,
    "anthropic/claude-fable-5.2": 3.0,
}
USAGE_IMAGE_FALLBACK_FACTORS = {
    "google/gemini-3.1-flash-lite-image": 1.0,
    "google/gemini-3.1-flash-lite-image:batch": 1.0,
    "google/gemini-nano-banana-3": 1.18,
    "openai/gpt-5.4-image-2": 3.0,
}


def _usage_image_cost_credits(model: str):
    """Resolve a live image unit price, recent observed charge, or verified probe."""
    aliases = globals().get("KAYA_PRICING_IMAGE_ALIASES", {})
    model_id = str(model or "").strip().lower()
    canonical = aliases.get(model_id, model_id)
    try:
        with db() as c:
            sync = c.execute("SELECT status FROM kaya_price_sync WHERE id=1").fetchone()
            if sync and sync[0] == "ok":
                row = c.execute(
                    "SELECT unit_price_toman,unit_price_credits FROM kaya_image_model_rates WHERE model=?",
                    (canonical,),
                ).fetchone()
                if row:
                    credits = float(row[1] or 0)
                    if math.isfinite(credits) and credits > 0:
                        return credits
                    toman = float(row[0] or 0)
                    fx = c.execute(
                        "SELECT toman_per_credit FROM kaya_credit_fx WHERE id=1 AND status='ok'"
                    ).fetchone()
                    if math.isfinite(toman) and toman > 0 and fx and float(fx[0]) > 0:
                        return toman / float(fx[0])
            cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            sample = c.execute(
                "SELECT MAX(credits) FROM kaya_image_usage_samples WHERE model=? AND observed_at>=?",
                (canonical, cutoff),
            ).fetchone()
            value = float(sample[0] or 0) if sample else 0.0
            if math.isfinite(value) and value > 0:
                return value
    except Exception:
        pass

    verified_samples = globals().get("KAYA_VERIFIED_IMAGE_COST_SAMPLES", {})
    verified = verified_samples.get(canonical) if isinstance(verified_samples, dict) else None
    if isinstance(verified, dict):
        try:
            value = float(verified.get("credits") or 0)
            if math.isfinite(value) and value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return None


def usage_model_credit_factor(
    model: str, kind: str, usage=None, *,
    actual_cost_credits=None, actual_cost_toman=None
):
    """Return a per-request relative cost factor, preferring authoritative actual cost."""
    def positive(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else None
        except (TypeError, ValueError):
            return None

    model_id = str(model or "").strip().lower()
    request_kind = str(kind or "").strip().lower()
    actual_credits = positive(actual_cost_credits)
    actual_toman = positive(actual_cost_toman)

    if request_kind in ("image", "image_generation"):
        baseline_ids = sorted(KAYA_GO_IMAGE_IDS)
        baseline = _usage_image_cost_credits(baseline_ids[0]) if baseline_ids else None
        if baseline and actual_credits:
            return max(1.0, min(100.0, actual_credits / baseline)), "actual_image_cost_credits"
        if baseline and actual_toman:
            try:
                toman_per_credit = positive(kaya_credit_toman_rate())
                if toman_per_credit:
                    return max(1.0, min(100.0, actual_toman / (baseline * toman_per_credit))), "actual_image_cost_toman"
            except Exception:
                pass
        catalog_cost = _usage_image_cost_credits(model_id)
        if catalog_cost and baseline:
            return max(1.0, min(100.0, catalog_cost / baseline)), "live_image_cost"
        return USAGE_IMAGE_FALLBACK_FACTORS.get(
            model_id, 3.0 if model_id in KAYA_PRO_ONLY_IMAGE_IDS else 1.0
        ), "fallback_image_cost"

    canonical = model_id
    for expected, aliases in KAYA_MODEL_USAGE_ALIASES.items():
        if model_id in aliases:
            canonical = expected
            break
    if canonical in KAYA_ALLOWED_MODEL_IDS:
        counts = usage_token_counts(usage)
        if counts:
            input_tokens, output_tokens = counts
            actual_rates = kaya_model_rates(canonical)
            baseline_costs_toman = []
            for baseline_model in KAYA_GO_TEXT_IDS:
                baseline_rates = kaya_model_rates(baseline_model)
                if baseline_rates:
                    cost = (
                        input_tokens * baseline_rates[0]
                        + output_tokens * baseline_rates[1]
                    ) / 1_000_000.0
                    if math.isfinite(cost) and cost > 0:
                        baseline_costs_toman.append(cost)
            if baseline_costs_toman:
                baseline_cost_toman = min(baseline_costs_toman)
                if actual_toman:
                    return max(1.0, min(100.0, actual_toman / baseline_cost_toman)), "actual_text_cost_toman"
                if actual_credits:
                    try:
                        toman_per_credit = positive(kaya_credit_toman_rate())
                        if toman_per_credit:
                            actual_cost_toman = actual_credits * toman_per_credit
                            return max(1.0, min(100.0, actual_cost_toman / baseline_cost_toman)), "actual_text_cost_credits"
                    except Exception:
                        pass
                if actual_rates:
                    actual_cost_toman = (
                        input_tokens * actual_rates[0]
                        + output_tokens * actual_rates[1]
                    ) / 1_000_000.0
                    if math.isfinite(actual_cost_toman) and actual_cost_toman > 0:
                        return max(1.0, min(100.0, actual_cost_toman / baseline_cost_toman)), "live_text_token_rates"
        return USAGE_TEXT_FALLBACK_FACTORS.get(canonical, 3.0), "fallback_text_model"
    return 1.0, "default"

def usage_credit_snapshot(user_id: int):
    """Return weighted rolling usage and start reset timers only after exhaustion."""
    uid = int(user_id)
    plan = current_subscription_plan(uid)
    monthly_limit = int(USAGE_CREDIT_MONTHLY_LIMITS.get(plan, USAGE_CREDIT_MONTHLY_LIMITS["free"]))
    specs = (
        ("6h", "-6 hours", timedelta(hours=6)),
        ("24h", "-24 hours", timedelta(hours=24)),
        ("30d", "-30 days", timedelta(days=30)),
    )
    now = datetime.now(timezone.utc)
    windows = {}
    with db() as c:
        for key, modifier, duration in specs:
            rows = c.execute(
                """SELECT ts,model,kind,total_tokens,detail FROM usage
                   WHERE user_id=? AND status IN ('ok','pending')
                     AND datetime(ts)>=datetime('now',?)
                     AND datetime(ts)<=datetime('now')
                   ORDER BY datetime(ts) ASC""",
                (uid, modifier),
            ).fetchall()
            tokens = requests = text_requests = image_requests = weighted = 0
            weighted_rows = []
            for row in rows:
                requests += 1
                row_tokens = max(0, int(row["total_tokens"] or 0))
                tokens += row_tokens
                kind = str(row["kind"] or "").lower()
                model = str(row["model"] or "").lower()
                detail = str(row["detail"] or "").lower()
                if kind in ("image", "image_generation"):
                    image_requests += 1
                elif kind == "text":
                    text_requests += 1
                meter_match = re.search(
                    r"\[drn_usage:meter_version=2;model_factor=([0-9.]+);model_factor_source=[a-z0-9_]+\]\s*$",
                    detail,
                )
                meter_v2 = bool(meter_match)
                if meter_v2:
                    try:
                        factor = float(meter_match.group(1))
                    except (TypeError, ValueError):
                        factor = usage_model_credit_factor(model, kind, {})[0]
                    factor = max(1.0, min(100.0, factor))
                else:
                    # Historical rows retain their original calculation until
                    # they naturally expire from the rolling usage windows.
                    factor = 1.0
                    if any(tag in model for tag in ("sonnet", "astra", "gpt-6.3", "gpt-5.4")):
                        factor = 3.0
                    elif any(tag in model for tag in ("gpt-6", "haiku", "deepseek-v4")):
                        factor = 1.6
                base = row_tokens
                if base <= 0 and kind in ("image", "image_generation"):
                    base = 5000
                elif base <= 0 and kind in ("image_analysis", "vision"):
                    base = 2500
                elif base <= 0 and kind == "text":
                    # Some free providers omit token usage entirely. A successful
                    # zero-token row must still consume a conservative request estimate,
                    # otherwise the Free plan can bypass its rolling 6h/24h limits.
                    base = 4000
                if not meter_v2:
                    if "drn_usage:thinking=1" in detail:
                        factor *= 1.5
                    if "web_search=1" in detail:
                        factor *= 1.2
                    if "mode=vision" in detail:
                        factor *= 1.4
                row_weight = max(0, int(round(base * factor)))
                weighted += row_weight
                try:
                    row_time = datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00"))
                    if row_time.tzinfo is None:
                        row_time = row_time.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    row_time = now
                weighted_rows.append((row_time, row_weight))

            # Free has no 30-day ceiling; 6h and 24h windows remain active.
            limit = 0 if plan == "free" and key == "30d" else max(
                1, int(round(monthly_limit * USAGE_CREDIT_WINDOW_FRACTIONS[key]))
            )
            used = int(weighted)
            reset_at = None
            if limit > 0 and used >= limit:
                remaining_after_expiry = used
                for row_time, row_weight in weighted_rows:
                    remaining_after_expiry -= row_weight
                    if remaining_after_expiry < limit:
                        reset_at = (row_time + duration).astimezone(timezone.utc).isoformat()
                        break
            windows[key] = {
                "requests": requests, "tokens": tokens, "weighted_credits": used,
                "limit_credits": limit, "remaining_credits": max(0, limit - used) if limit else 0,
                "percent": min(100, int(round(used / limit * 100))) if limit else 0,
                "text_requests": text_requests, "image_requests": image_requests,
                "exhausted": bool(limit > 0 and used >= limit),
                "reset_at": reset_at,
            }
    return {"plan": plan, "windows": windows, "generated_at": now.isoformat()}


def subscription_usage(user_id: int):
    if current_subscription_plan(user_id) == "free":
        return free_usage_count(user_id, "text"), free_usage_count(user_id, "image")
    snapshot = usage_credit_snapshot(user_id)
    return int(snapshot["windows"]["24h"]["weighted_credits"]), int(snapshot["windows"]["24h"]["image_requests"])


def reserve_subscription_quota(user_id: int, kind: str) -> tuple[bool, int, int]:
    """Check rolling weighted credits; successful usage is charged from the shared usage ledger."""
    plan = current_subscription_plan(int(user_id))
    if int(user_id) == ADMIN_ID:
        return True, 10**9, 10**9
    if kind not in ("text", "image", "image_analysis"):
        raise ValueError("Invalid subscription quota kind")
    selection = APP_REQUEST_SELECTION.get() or {}
    model = str(selection.get("model") or "").lower()
    factor = 1.0
    if any(tag in model for tag in ("sonnet", "astra", "gpt-6.3", "gpt-5.4")):
        factor = 3.0
    elif any(tag in model for tag in ("gpt-6", "haiku", "deepseek-v4")):
        factor = 1.6
    base_estimate = {"text": 4000, "image_analysis": 3000, "image": 6000}[kind]
    estimate = max(1, int(round(base_estimate * factor)))
    snapshot = usage_credit_snapshot(int(user_id))
    # Do not reject a request merely because its estimate would overshoot a
    # window. The actual successful usage is recorded, and the next request is
    # blocked only after the measured rolling balance reaches its limit.
    active_windows = ("6h", "24h") if plan == "free" else ("6h", "24h", "30d")
    for key in active_windows:
        window = snapshot["windows"][key]
        limit = int(window["limit_credits"])
        used = int(window["weighted_credits"])
        if limit > 0 and used >= limit:
            return False, limit, 0
    tightest = min(
        (snapshot["windows"][key] for key in active_windows),
        key=lambda item: int(item["remaining_credits"]),
    )
    return True, int(tightest["limit_credits"]), int(tightest["remaining_credits"])


def release_subscription_quota(user_id: int, kind: str):
    # No counter is pre-consumed. Failed/cancelled requests are absent from status='ok'
    # usage and therefore do not spend rolling credits.
    return None


def subscription_set_plan(user_id: int, plan: str, days=30, preserve_expiry=False):
    if plan not in ("go", "plus", "pro"):
        raise ValueError("Invalid subscription plan")

    now = datetime.now(timezone.utc)
    now_value = now.isoformat()

    with db() as c:
        row = c.execute(
            "SELECT plan, starts_at, expires_at FROM subscriptions WHERE user_id=?",
            (int(user_id),)
        ).fetchone()

        if row:
            try:
                old_exp = datetime.fromisoformat(
                    str(row["expires_at"]).replace("Z", "+00:00")
                )
                if old_exp.tzinfo is None:
                    old_exp = old_exp.replace(tzinfo=timezone.utc)
                active = old_exp > now
            except Exception:
                active = False
        else:
            active = False

        # Administrator changes an active subscription's tier without
        # changing either date or any wallet/subscription grant balance.
        if preserve_expiry and row and active:
            c.execute(
                "UPDATE subscriptions SET plan=?, updated_at=? WHERE user_id=?",
                (plan, now_value, int(user_id))
            )
            return

        # Normal user purchase/renewal behavior.
        start = now
        original_start = now_value

        if row and active and str(row["plan"]) == plan:
            start = old_exp
            original_start = row["starts_at"] or now_value

        expiry = start + timedelta(days=int(days))

        c.execute(
            "INSERT INTO subscriptions "
            "(user_id,plan,starts_at,expires_at,nsfw_enabled,"
            "nsfw_text_locked,nsfw_image_locked,web_search_enabled,updated_at) "
            "VALUES(?,?,?,?,1,1,1,0,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "plan=excluded.plan, starts_at=excluded.starts_at, "
            "expires_at=excluded.expires_at, nsfw_enabled=1, "
            "nsfw_text_locked=1, nsfw_image_locked=1, "
            "web_search_enabled=0, updated_at=excluded.updated_at",
            (
                int(user_id), plan, original_start,
                expiry.isoformat(), now_value
            )
        )



def subscription_grant_tenths(plan: str) -> int:
    """Legacy compatibility: subscriptions no longer grant spendable wallet credit."""
    if plan not in SUBSCRIPTION_PRICES_TOMAN:
        raise ValueError("Invalid subscription plan")
    return 0


def credit_subscription_purchase(user_id: int, plan: str, payment_id: int, created_at=None, wallet_tenths=None) -> int:
    """Idempotently activate a paid tier without granting spendable wallet credit."""
    if plan not in SUBSCRIPTION_PRICES_TOMAN:
        raise ValueError("Invalid subscription plan")
    now = created_at or datetime.now(timezone.utc).isoformat()
    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO subscription_grants(payment_id,user_id,plan,wallet_tenths,created_at) VALUES(?,?,?,?,?)",
            (int(payment_id), int(user_id), plan, 0, now),
        )
    subscription_set_plan(int(user_id), plan, SUBSCRIPTION_DAYS)
    return 0


def subscription_web_search_enabled(user_id: int) -> bool:
    if current_subscription_plan(user_id) not in ("go", "plus", "pro"):
        return False
    with db() as c:
        row = c.execute("SELECT web_search_enabled FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
    return bool(row[0]) if row else False

def subscription_text(user_id, lang="fa"):
    """Subscription overview; customer consumption is based on rolling weighted credits."""
    plan = current_subscription_plan(user_id)
    with db() as c:
        row = c.execute("SELECT expires_at FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
    expiry = row["expires_at"][:10] if row and plan != "free" else "—"
    go_price = f"{SUBSCRIPTION_PRICES_TOMAN['go']:,}"
    plus_price = f"{SUBSCRIPTION_PRICES_TOMAN['plus']:,}"
    pro_price = f"{SUBSCRIPTION_PRICES_TOMAN['pro']:,}"
    if lang == "en":
        return ("<b>💎 Drn AI · Plans & Pricing</b>\n"
                "Choose a plan to see its models, rolling usage credits and features.\n\n"
                f"Your plan: <b>{plan.upper() if plan != 'free' else 'FREE'}</b> · Expires: <b>{expiry}</b>\n\n"
                "<b>30-day plans</b>\n"
                "🆓 FREE · No charge\n"
                f"⚡ GO · {go_price} Toman\n"
                f"💎 PLUS · {plus_price} Toman\n"
                f"🔥 PRO · {pro_price} Toman\n\n"
                "Usage is measured in weighted credits across rolling 6h, 24h and 30d windows.")
    return ("<b>💎 اشتراک‌ها و تعرفه‌های Drn AI</b>\n"
            "برای مشاهده مدل‌ها، اعتبار مصرف شناور و امکانات هر پلن، آن را انتخاب کن.\n\n"
            f"پلن فعلی: <b>{plan.upper() if plan != 'free' else 'رایگان'}</b> · اعتبار تا: <b>{expiry}</b>\n\n"
            "<b>اشتراک‌های ۳۰ روزه</b>\n"
            "🆓 FREE · رایگان\n"
            f"⚡ GO · {go_price} تومان\n"
            f"💎 PLUS · {plus_price} تومان\n"
            f"🔥 PRO · {pro_price} تومان\n\n"
            "مصرف بر اساس اعتبار وزنی در بازه‌های شناور ۶ساعته، ۲۴ساعته و ۳۰روزه محاسبه می‌شود.")


def subscription_plan_detail_text(plan: str, lang="fa"):
    """Canonical customer-facing plan comparison, shared by Telegram and the app."""
    plan = normalize_subscription_plan(plan)
    monthly = USAGE_CREDIT_MONTHLY_LIMITS[plan]
    limits = {
        "6h": int(round(monthly * USAGE_CREDIT_WINDOW_FRACTIONS["6h"])),
        "24h": int(round(monthly * USAGE_CREDIT_WINDOW_FRACTIONS["24h"])),
        "30d": 0 if plan == "free" else monthly,
    }
    text_models_fa = {
        "free": "مدل‌های رایگان کاتالوگ",
        "go": "GPT-5 Nano و DeepSeek V4.1 Flash 1214",
        "plus": "تمام مدل‌های GO به‌علاوه GPT-6 Luna، Claude Haiku 5.5 و DeepSeek V4.1 Flash 1017",
        "pro": "تمام مدل‌های PLUS به‌علاوه Claude Sonnet 5.6، GPT-6.3 Astra و Claude Fable 5.2",
    }
    text_models_en = {
        "free": "Free provider model catalog",
        "go": "GPT-5 Nano and DeepSeek V4.1 Flash 1214",
        "plus": "All GO models plus GPT-6 Luna, Claude Haiku 5.5 and DeepSeek V4.1 Flash 1017",
        "pro": "All PLUS models plus Claude Sonnet 5.6, GPT-6.3 Astra and Claude Fable 5.2",
    }
    image_models_fa = {
        "free": "مدل‌های رایگان تصویر",
        "go": "Gemini 3.1 Flash Lite Image؛ تنها مدل پولی تصویر این پلن",
        "plus": "مدل GO به‌علاوه Nano Banana 3",
        "pro": "مدل‌های PLUS به‌علاوه GPT-5.4 Image 2",
    }
    image_models_en = {
        "free": "Free image models",
        "go": "Gemini 3.1 Flash Lite Image; the only paid image model in this tier",
        "plus": "GO image model plus Nano Banana 3",
        "pro": "PLUS image models plus GPT-5.4 Image 2",
    }
    file_daily = SUBSCRIPTION_FILE_DAILY_LIMITS[plan]
    file_mb = SUBSCRIPTION_FILE_MAX_BYTES[plan] // (1024 * 1024)
    voice_daily = SUBSCRIPTION_VOICE_DAILY_LIMITS[plan]
    memory_chars = SUBSCRIPTION_MEMORY_CHARACTER_LIMITS[plan]
    context_tokens = SUBSCRIPTION_CONTEXT_TOKEN_LIMITS[plan]
    history_messages = SUBSCRIPTION_HISTORY_MESSAGE_LIMITS[plan]
    web_search = plan in ("go", "plus", "pro")
    thinking = plan in ("go", "plus", "pro")
    nsfw = plan in ("plus", "pro")
    if lang == "en":
        price = "Free" if plan == "free" else f"{SUBSCRIPTION_PRICES_TOMAN[plan]:,} Toman"
        duration = "no expiry" if plan == "free" else "30 days"
        window_30d = "no cap" if plan == "free" else f"{limits['30d']:,}"
        lines = [
            f"<b>{plan.upper()} · {price} · {duration}</b>",
            f"Text models: {text_models_en[plan]}",
            f"Image models: {image_models_en[plan]}",
            f"Web Search: {'included (GO+; server availability applies)' if web_search else 'not included'}",
            f"Thinking Mode: {'included (GO+; selected text model must be available)' if thinking else 'not included'}",
            f"NSFW text/image lock settings: {'included (PLUS+)' if nsfw else 'not included'}",
            f"File analysis in the app: {file_daily}/day" + (f", up to {file_mb} MB per file" if file_daily else ""),
            f"Voice processing in the app: {voice_daily}/day",
            f"Saved memory: {memory_chars:,} characters",
            f"Conversation context: {context_tokens:,} tokens; up to {history_messages} retained messages",
            f"Rolling usage credits (6h / 24h / 30d): {limits['6h']:,} / {limits['24h']:,} / {window_30d}",
            "Chat, image generation and image analysis share weighted credits; file and voice have separate daily limits.",
        ]
    else:
        price = "رایگان" if plan == "free" else f"{SUBSCRIPTION_PRICES_TOMAN[plan]:,} تومان"
        duration = "بدون انقضا" if plan == "free" else "۳۰ روز"
        window_30d = "بدون سقف" if plan == "free" else f"{limits['30d']:,}"
        lines = [
            f"<b>{plan.upper()} · {price} · {duration}</b>",
            f"مدل‌های متنی: {text_models_fa[plan]}",
            f"مدل‌های تصویر: {image_models_fa[plan]}",
            f"Web Search: {'فعال برای GO به بالا (با رعایت دسترسی مدل و فعال بودن سرویس سرور)' if web_search else 'در این پلن فعال نیست'}",
            f"Thinking: {'فعال برای GO به بالا و مدل‌های مجاز پلن' if thinking else 'در این پلن فعال نیست'}",
            f"تنظیمات قفل NSFW متن و تصویر: {'فعال از PLUS به بالا' if nsfw else 'در این پلن فعال نیست؛ از PLUS به بالا'}",
            f"تحلیل فایل در اپ: {file_daily} بار در روز" + (f" · حداکثر {file_mb} مگابایت برای هر فایل" if file_daily else ""),
            f"پردازش صوت در اپ: {voice_daily} بار در روز",
            f"حافظه ذخیره‌شده: {memory_chars:,} کاراکتر",
            f"زمینه گفتگو: {context_tokens:,} توکن · نگهداری حداکثر {history_messages} پیام",
            f"اعتبار شناور (۶ ساعت / ۲۴ ساعت / ۳۰ روز): {limits['6h']:,} / {limits['24h']:,} / {window_30d}",
            "چت، تولید تصویر و تحلیل تصویر از اعتبار وزنی مشترک استفاده می‌کنند؛ فایل و صوت سهمیه روزانه جدا دارند.",
        ]
    return "\n".join(f"• {line}" for line in lines)


def subscription_plan_detail_keyboard(plan: str, lang="fa"):
    rows = []
    if plan != "free":
        price = SUBSCRIPTION_PRICES_TOMAN[plan]
        label = f"💳 خرید اشتراک {plan.upper()} · {price:,} تومان" if lang != "en" else f"💳 Buy {plan.upper()} · {price:,} Toman"
        rows.append([InlineKeyboardButton(label, callback_data=f"subscription:buy:{plan}")])
    rows.append([InlineKeyboardButton("📊 مقایسه پلن‌ها" if lang != "en" else "📊 Compare plans", callback_data="subscriptions")])
    rows.append([InlineKeyboardButton("🏠 منوی اصلی" if lang != "en" else "🏠 Main menu", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def subscription_keyboard(user_id, lang="fa"):
    rows = []
    labels = {
        "free": "🆓 جزئیات FREE" if lang != "en" else "🆓 FREE details",
        "go": "⚡ جزئیات GO" if lang != "en" else "⚡ GO details",
        "plus": "💎 جزئیات PLUS" if lang != "en" else "💎 PLUS details",
        "pro": "🔥 جزئیات PRO" if lang != "en" else "🔥 PRO details",
    }
    for key in ("free", "go", "plus", "pro"):
        rows.append([InlineKeyboardButton(labels[key], callback_data=f"subscription:details:{key}")])
    rows.append([InlineKeyboardButton("🏠 منوی اصلی" if lang != "en" else "🏠 Main menu", callback_data="home")])
    return InlineKeyboardMarkup(rows)

async def subscription_live_price(plan: str):
    """Calculate a 30-day subscription price from verified KayaAI costs only.

    Each enabled model must have recent successful exact-model cost evidence,
    an explicitly priced per-image catalog entry, or a controlled inline-USD
    sample matched to account credit deltas. Within-model averages are weighted
    by observed request counts across the plan's unchanged model set. No failed
    request, generic token-to-image conversion, or estimated rate is accepted.
    """
    if plan not in ("go", "plus", "pro") or not KAYA_API_KEY:
        return None

    # Refresh the public catalog/FX snapshot before using any catalog fallback.
    try:
        sync_ok, sync_detail = await sync_kaya_catalog(force=False)
    except Exception as exc:
        logging.getLogger("drn").exception("subscription catalog refresh failed")
        raise RuntimeError("همگام‌سازی زنده کاتالوگ و نرخ تبدیل KayaAI ناموفق بود؛ فاکتور صادر نمی‌شود.") from exc
    if not sync_ok:
        raise RuntimeError("همگام‌سازی زنده کاتالوگ و نرخ تبدیل KayaAI معتبر نیست؛ فاکتور صادر نمی‌شود. " + str(sync_detail)[:240])

    base = PROVIDERS["kaya"]["base"].rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    try:
        rows = []
        async with httpx.AsyncClient(timeout=25) as client:
            for offset in range(0, 5000, 100):
                response = await client.get(
                    base + f"/account/usage?limit=100&offset={offset}",
                    headers={"Authorization": f"Bearer {KAYA_API_KEY}"},
                )
                response.raise_for_status()
                payload = response.json()
                history = payload.get("history") if isinstance(payload, dict) else None
                page_rows = history.get("items") if isinstance(history, dict) else None
                if not isinstance(page_rows, list):
                    raise RuntimeError("KayaAI usage history has no history.items array")
                rows.extend(item for item in page_rows if isinstance(item, dict))
                has_more = history.get("hasMore") if isinstance(history, dict) else None
                if has_more is False or not page_rows:
                    break
                if offset >= 4900 and has_more is True:
                    raise RuntimeError("KayaAI usage history exceeds the safe 5,000-row pricing window")
                if has_more is None and len(page_rows) < 100:
                    break
    except Exception as exc:
        logging.getLogger("drn").warning("subscription usage-history read failed: %s", exc)
        raise RuntimeError("خواندن تاریخچه مصرف KayaAI ناموفق بود؛ قیمت‌گذاری متوقف شد.") from exc

    plus_text_keys = ["openai/gpt-6-luna", "deepseek/deepseek-v4.1-flash-1017"]
    pro_text_keys = plus_text_keys + ["openai/gpt-6.3-astra", "anthropic/claude-sonnet-5.6", "anthropic/claude-fable-5.2"]
    
    plus_image_keys = ["google/gemini-3.1-flash-lite-image:batch"]
    pro_image_keys = plus_image_keys + ["google/gemini-nano-banana-3", "openai/gpt-5.4-image-2"]
    # GPT-5.4 Image 2 is included in Pro; its measured cost is required for Pro pricing.
    
    text_keys = plus_text_keys if plan == "plus" else pro_text_keys
    image_keys = plus_image_keys if plan == "plus" else pro_image_keys

    aliases = {
        key: {str(value).strip().lower() for value in values}
        for key, values in KAYA_MODEL_USAGE_ALIASES.items()
    }

    # Read a successful status explicitly. In particular, KayaAI's
    # "insufficient_credits" rows must never count as billable price samples.
    def successful(item):
        good = {"success", "succeeded", "completed", "complete", "ok"}
        bad = {"failed", "failure", "error", "cancelled", "canceled", "rejected",
               "insufficient_credits", "timeout", "timed_out"}
        statuses = [str(node.get(key, "")).strip().lower()
                    for node in _kaya_usage_dicts(item) for key in ("status", "state")
                    if node.get(key) is not None]
        return bool(statuses) and not any(x in bad for x in statuses) and any(x in good for x in statuses)

    def token_count(item, key):
        candidates = [item.get(key)]
        for parent_key in ("usage", "details"):
            parent = item.get(parent_key)
            if isinstance(parent, dict):
                candidates.append(parent.get(key))
        for raw in candidates:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 0:
                return value
        return None

    with db() as c:
        fx_row = c.execute(
            "SELECT toman_per_credit FROM kaya_credit_fx WHERE id=1 AND status='ok'"
        ).fetchone()
        fx = float(fx_row[0]) if fx_row else 0.0
        catalog_text = {
            row[0]: (float(row[1]), float(row[2]))
            for row in c.execute(
                "SELECT model,input_toman_m,output_toman_m FROM kaya_model_rates"
            ).fetchall()
        }
        catalog_image = {
            row[0]: (row[1], row[2], row[3], row[4])
            for row in c.execute(
                "SELECT model,unit_price_toman,unit_price_credits,source,raw_card_text FROM kaya_image_model_rates"
            ).fetchall()
        }
        sample_cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        image_usage_samples = {}
        for row in c.execute(
            "SELECT model,AVG(credits),COUNT(*) FROM kaya_image_usage_samples WHERE observed_at>=? GROUP BY model",
            (sample_cutoff,),
        ).fetchall():
            image_usage_samples[row[0]] = (float(row[1]), int(row[2]))
        sync_row = c.execute(
            "SELECT status FROM kaya_price_sync WHERE id=1"
        ).fetchone()
    fx_valid = math.isfinite(fx) and fx > 0 and bool(sync_row and sync_row[0] == "ok")
    if not fx_valid:
        raise RuntimeError("نرخ تبدیل معتبر و همگام‌شده اعتبار KayaAI در دسترس نیست.")

    pricing_audit = []
    def weighted_actual_cost_credits(model_keys, request_type):
        """Estimate one request using the observed model mix, not the most expensive model.

        Each eligible model must still have recent, successful, exact-model evidence.
        Costs are averaged within a model, then weighted by the number of observed
        requests for that model. This changes pricing only; it does not change model
        access, rolling usage credits, output caps, or the 30-day billing period.
        """
        model_cost_sum = 0.0
        model_request_count = 0
        missing_models = []

        for canonical in model_keys:
            wanted = aliases.get(canonical, {canonical.lower()})
            observed = []
            observed_sources = []

            for item in rows:
                if not kaya_usage_history_is_recent(item, days=30):
                    continue
                if not any(kaya_usage_history_matches_model(item, alias) for alias in wanted):
                    continue
                if not successful(item) or not kaya_usage_history_type_matches(item, request_type):
                    continue

                credits = kaya_usage_history_credits(item)
                if credits is not None:
                    observed.append(float(credits))
                    observed_sources.append("recent_successful_usage_history_credits")
                    continue

                # For text, use actual tokens from this successful request and
                # the currently synchronized per-million catalog rates.
                if request_type == "chat" and canonical in catalog_text:
                    in_tokens = token_count(item, "inputTokens")
                    out_tokens = token_count(item, "outputTokens")
                    if in_tokens is None or out_tokens is None or (in_tokens + out_tokens) <= 0:
                        continue
                    in_rate, out_rate = catalog_text[canonical]
                    cost_toman = (in_tokens * in_rate + out_tokens * out_rate) / 1_000_000.0
                    if math.isfinite(cost_toman) and cost_toman > 0:
                        observed.append(cost_toman / fx)
                        observed_sources.append("actual_request_tokens_x_live_catalog")

            sample_count = len(observed)
            if request_type == "image" and sample_count == 0:
                sample = image_usage_samples.get(canonical)
                if sample and sample[0] > 0 and sample[1] > 0:
                    observed = [sample[0]]
                    sample_count = sample[1]
                    observed_sources.append("average_verified_inline_usage_samples")

            # A catalog image price is used only when there is no measured sample.
            # Never mix a catalog list price and a measured charge as separate samples.
            if request_type == "image" and sample_count == 0 and canonical in catalog_image:
                price_toman, price_credits, price_source, _raw_card_text = catalog_image[canonical]
                allowed_sources = {
                    "kayaai_models_per_image", "kayaai_model_detail_per_image",
                    "kayaai_usage_history_max_1plus", "kayaai_verified_inline_usage_usd",
                }
                if price_source in allowed_sources:
                    candidates = []
                    try:
                        if price_toman is not None and float(price_toman) > 0:
                            candidates.append(float(price_toman) / fx)
                        if price_credits is not None and float(price_credits) > 0:
                            candidates.append(float(price_credits))
                    except (TypeError, ValueError):
                        candidates = []
                    if candidates:
                        observed = [max(candidates)]
                        sample_count = 1
                        observed_sources.append("explicit_per_image_catalog_fallback")

            if not observed or sample_count <= 0:
                missing_models.append(canonical)
                continue

            model_average = sum(observed) / len(observed)
            if not math.isfinite(model_average) or model_average <= 0:
                missing_models.append(canonical)
                continue

            model_cost_sum += model_average * sample_count
            model_request_count += sample_count
            source_label = "+".join(sorted(set(observed_sources)))
            pricing_audit.append(
                f"{canonical}=avg:{model_average:.6f} credits n={sample_count} ({source_label})"
            )

        if missing_models:
            logging.getLogger("drn").warning(
                "subscription price blocked: no recent verified %s cost for %s",
                request_type, ",".join(missing_models),
            )
            raise RuntimeError(", ".join(missing_models))
        if model_request_count <= 0:
            return None
        return model_cost_sum / model_request_count

    missing_details = []
    try:
        text_cost = weighted_actual_cost_credits(text_keys, "chat")
    except RuntimeError as exc:
        missing_details.append("مدل‌های متنی: " + str(exc))
        text_cost = None
    try:
        image_cost = weighted_actual_cost_credits(image_keys, "image")
    except RuntimeError as exc:
        missing_details.append("مدل‌های تصویر: " + str(exc))
        image_cost = None
    if missing_details:
        raise RuntimeError("؛ ".join(missing_details))
    if text_cost is None or image_cost is None:
        raise RuntimeError("هزینه واقعی همه مدل‌های پلن قابل تأیید نیست.")

    daily_text, daily_image_analysis, daily_image_generation = subscription_limits(plan)
    total_credits = (text_cost * (daily_text + daily_image_analysis) +
                     image_cost * daily_image_generation) * 30
    provider_cost_toman = total_credits * fx
    margin = 0.25
    # Subscription pricing always targets a fixed 25% true gross margin; the legacy
    # wallet markup setting must not change subscription profitability.
    sale_toman = provider_cost_toman / (1.0 - margin)
    if not math.isfinite(sale_toman) or sale_toman <= 0:
        return None
    logging.getLogger("drn").info(
        "subscription price audit plan=%s quota_text=%s/day quota_image=%s/day days=30 "
        "text_weighted_avg=%.6f credits image_weighted_avg=%.6f credits total=%.6f credits fx=%.4f "
        "provider_cost_toman=%.2f profit_mode=%s profit_percent=%.2f sale_toman=%.2f sources=[%s]",
        plan, daily_text, daily_image, text_cost, image_cost, total_credits, fx,
        provider_cost_toman, "gross_margin", margin * 100.0, sale_toman, "; ".join(pricing_audit),
    )
    return int(math.ceil(sale_toman * 10))  # Toman -> Rial.

def kaya_paid_models_page_text(lang: str = "fa", ws_mode: str = "auto", page: int = 0, user_id=None) -> str:
    """Build a Telegram-safe description for only the currently visible model page."""
    is_en = lang == "en"
    models = get_kaya_fixed_models(lang, user_id=user_id)
    page_size = 10
    max_page = max(0, (len(models) - 1) // page_size)
    page = max(0, min(int(page), max_page))
    start = page * page_size
    desc_map = KAYA_TEXT_MODEL_DESCRIPTIONS_EN if is_en else KAYA_TEXT_MODEL_DESCRIPTIONS
    default_desc = "Paid language model for chat and text generation." if is_en else "مدل زبانی پولی برای گفت‌وگو و تولید متن."
    notes = [
        t(lang, "text_paid_header"),
        vip_promo_banner("text", ws_mode, web_search_status_badge(None, ws_mode, lang=lang), lang=lang),
        "",
        t(lang, "text_paid_pick"),
        (f"Page {page + 1}" if is_en else f"صفحه {page + 1}"),
        "",
    ]
    base_text = "\n\n".join(notes)
    visible_blocks = []
    for i, (model_id, label) in enumerate(models[start:start + page_size], start + 1):
        description = str(desc_map.get(model_id, default_desc))[:220]
        price = str(text_price_hint(model_id, lang=lang))[:140]
        block = f"<b>{i}. {html_escape(str(label)[:90])}</b>\n{html_escape(description)}\n{html_escape(price)}"
        candidate = base_text + "\n\n" + "\n\n".join(visible_blocks + [block])
        if len(candidate) > 3700:
            break
        visible_blocks.append(block)
    footer = t(lang, "img_pick_prompt")
    result = base_text + ("\n\n" + "\n\n".join(visible_blocks) if visible_blocks else "")
    if footer and len(result) + len(footer) + 2 <= 3900:
        result += "\n\n" + footer
    # Build complete blocks only; never cut an HTML tag or exceed Telegram's 4096 limit.
    return result[:3900]


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user_id = q.from_user.id
    action = q.data
    lang = get_user_lang(user_id, context)
    if user_id != ADMIN_ID:
        await q.answer(t(lang, "admin_denied"), show_alert=True)
        return
    if action != "admin_login" and not action.startswith(("admin:", "payment:approve:", "payment:reject:")):
        await q.answer("عملیات نامعتبر است.", show_alert=True)
        return
    if action != "admin_login" and not admin_session_active(user_id):
        await ask_admin_password(update, context)
        return
    # Keep paid model catalog visible to every plan; subscription checks happen on selection.
    if action in ("text:tier:paid", "provider:kaya"):
        # Normalize every entry path into the same paid-model selector.
        # Previously provider:kaya depended on a stale text_tier value and
        # could leave the user on an intermediate provider screen.
        context.user_data["text_tier"] = "paid"
        context.user_data["mode"] = "text"
        set_provider(user_id, "kaya")
        action = "text:category:paid"
    # Subscription purchase callbacks acknowledge themselves after displaying
    # a progress state. Answering them here as well caused a second answer on
    # the unavailable-price branch, making purchase buttons appear broken.
    is_subscription_purchase = action.startswith("subscription:buy:")
    if (action not in ("text:category:paid", "provider:kaya", "image:tier:paid", "image:tier:paid:list")
            and not is_subscription_purchase
            and not action.startswith(("paid_ws:", "nsfw:", "wallet:buy:", "paid_thinking:"))
            and action != "subscription:websearch:toggle"):
        await q.answer()
    if (user_id == ADMIN_ID and action.startswith(("admin:", "payment:approve:", "payment:reject:"))
            and not admin_session_active(user_id)):
        await ask_admin_password(update, context)
        return
    if action == "paid_thinking:toggle":
        plan = current_subscription_plan(user_id)
        if plan not in ("go", "plus", "pro"):
            await q.answer("حالت تفکر به اشتراک GO یا بالاتر نیاز دارد." if lang != "en" else "Thinking requires Go or higher.", show_alert=True)
            return
        model = selected_model(user_id, "kaya")
        if model in KAYA_ALLOWED_MODEL_IDS and not subscription_model_allowed(user_id, model, "text"):
            await q.answer("مدل انتخاب‌شده در پلن فعلی مجاز نیست." if lang != "en" else "The selected model is not available on your plan.", show_alert=True)
            return
        enabled = _drn_set_paid_feature_state(user_id, "thinking", not _drn_paid_feature_state_from_user(user_id, "thinking"))
        toast = ("حالت تفکر روشن شد." if enabled else "حالت تفکر خاموش شد.") if lang != "en" else ("Thinking enabled." if enabled else "Thinking disabled.")
        await q.answer(toast)
        ws_mode = context.user_data.get("paid_web_search_mode", "auto")
        await q.edit_message_reply_markup(reply_markup=kaya_fixed_model_keyboard(user_id, ws_mode, lang=lang, page=0))
        return
    if action == "chat:new":
        clear_history(context, user_id)
        await q.message.reply_text(t(lang, "reset_done"))
        return
    if action == "admin_login":
        if user_id != ADMIN_ID:
            await q.answer(t(lang, "admin_denied"), show_alert=False)
            return
        context.user_data["mode"] = None
        if admin_session_active(user_id):
            context.user_data["awaiting_admin_password"] = False
            await show_admin_panel(update, context)
            return
        context.user_data["awaiting_admin_password"] = True
        await q.message.reply_text(t(lang, "admin_pw_prompt"))
    elif action == "admin:subs" or action.startswith("admin:subs:page:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id): await ask_admin_password(update,context); return
        page=int(action.rsplit(":",1)[1]) if action.startswith("admin:subs:page:") else 0
        title,kb=_admin_subscription_list(page,lang); await q.edit_message_text(title,parse_mode="HTML",reply_markup=kb)
    elif action.startswith("admin:subuser:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id): await ask_admin_password(update,context); return
        title,kb=_admin_subscription_user(int(action.split(":",2)[2]),lang)
        if title is None: await q.answer("کاربر پیدا نشد.",show_alert=False); return
        await q.edit_message_text(title,parse_mode="HTML",reply_markup=kb)
    elif action.startswith("admin:subset:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id): await ask_admin_password(update,context); return
        _,_,uid,plan,days=action.split(":"); await _admin_apply_subscription_change(q,context,"change_plan",uid,plan,int(days))
    elif action.startswith("admin:subremove:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id): await ask_admin_password(update,context); return
        await _admin_apply_subscription_change(q,context,"revoke",action.split(":",2)[2])
    elif action.startswith("admin:subcancel:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id): await ask_admin_password(update,context); return
        await _admin_apply_subscription_change(q,context,"cancel",action.split(":",2)[2])
    elif action == "lang_menu":
        cur_lang = get_user_lang(user_id, context)
        txt = (
            "زبان 🇮🇷 ربات را انتخاب کن / 🇬🇧 Choose bot language:\n\n"
            f"Current: <b>{'فارسی 🇮🇷' if cur_lang == 'fa' else '🇬🇧 English'}</b>"
        )
        await q.edit_message_text(txt, parse_mode="HTML", reply_markup=lang_picker_keyboard())
    elif action in ("lang:fa", "lang:en"):
        chosen_lang = action.split(":", 1)[1]
        set_user_lang(user_id, chosen_lang, context)
        context.user_data["mode"] = None
        await q.answer("🇬🇧 English selected" if chosen_lang == "en" else "فارسی 🇮🇷 انتخاب شد", show_alert=False)
        await q.edit_message_text(
            welcome_text(html_escape(q.from_user.first_name or ""), lang=chosen_lang),
            parse_mode="HTML",
            reply_markup=main_menu(user_id, lang=chosen_lang),
        )
    elif action == "support":
        context.user_data["mode"] = None
        if lang == "en":
            support_text = (
                "🛟 <b>Support</b>\n\n"
                "To report a problem, describe what happened, which section you were using, and include the exact error message or a screenshot if possible. "
                "Please send your report through this Support section.\n\n"
                "💬 Direct support: <a href=\"https://t.me/Drnqx\">@Drnqx</a>"
            )
        else:
            support_text = (
                "<b>بخش 🛟 پشتیبانی</b>\n\n"
                "برای گزارش مشکل، توضیح دهید چه اتفاقی افتاده، در کدام بخش بودید و در صورت امکان متن دقیق خطا یا تصویر آن را ارسال کنید. "
                "گزارش مشکلات را از همین بخش پشتیبانی پیگیری کنید.\n\n"
                "ارتباط 💬 مستقیم با پشتیبانی: <a href=\"https://t.me/Drnqx\">@Drnqx</a>"
            )
        await q.edit_message_text(
            support_text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]
            ]),
        )
    elif action == "home":
        context.user_data["mode"] = None
        context.user_data["awaiting_admin_password"] = False
        context.user_data["awaiting_promo_code"] = False
        cur_lang = get_user_lang(user_id, context)
        await q.edit_message_text(
            welcome_text(html_escape(q.from_user.first_name or ""), lang=cur_lang),
            parse_mode="HTML",
            reply_markup=main_menu(user_id, lang=cur_lang),
        )
    elif action == "text":
        context.user_data["mode"] = "text"
        context.user_data.pop("text_tier", None)
        await q.edit_message_text(
            t(lang, "text_title"),
            reply_markup=text_tier_keyboard(user_id, lang=lang)
        )
    elif action == "image":
        context.user_data["mode"] = "image"
        provider = selected_image_provider(user_id)
        imodel = selected_image_model(user_id)
        provider_label = t(lang, "provider_paid") if provider == "kaya" else t(lang, "provider_free")
        img_unlocked, _, _ = _paid_image_unlock_status(user_id)
        paid_img_btn = t(lang, "img_paid_unlocked_btn") if img_unlocked else t(lang, "img_paid_locked_btn")
        unset_lbl = "Not selected" if lang == "en" else "انتخاب نشده"
        await q.edit_message_text(
            t(lang, "image_title", provider_label=provider_label, model=html_escape(imodel or unset_lbl)),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(t(lang, "img_free_btn"), callback_data="image:tier:free"),
                    InlineKeyboardButton(paid_img_btn, callback_data="image:tier:paid"),
                ],
                [nsfw_control_button(user_id, "image", lang)],
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]]))
    elif action == "image:tier:free":
        # Match the free-text flow: fetch the live top seven and let the user pick.
        context.user_data["mode"] = "image"
        await q.edit_message_text(t(lang, "img_fetching_free"))
        try:
            models = await fetch_horde_image_models()
            models = models[:7]
            if not models:
                raise RuntimeError("هیچ مدل تصویری در فهرست AI Horde پیدا نشد.")
            context.user_data["model_list"] = models
            context.user_data["model_list_mode"] = "image"
            context.user_data["model_category"] = "free"
            context.user_data["model_popularity"] = {}
            selected = selected_image_model(user_id)
            keyboard = model_keyboard(
                models, 0, "imagemodel", selected, {},
                back_callback="home", lang=lang
            )
            image_notes = [
                t(lang, "img_free_header"),
                t(lang, "img_free_sub", count=len(models)),
                t(lang, "img_free_note"),
                ""
            ]
            for i, item in enumerate(models, 1):
                mid, label, status, note = item[:4]
                image_notes.append(
                    f"<b>{i}. {html_escape(label[:100])}</b>\n"
                    f"{html_escape(image_model_summary(label, note, lang=lang))}"
                )
            image_notes.extend(["", t(lang, "img_pick_prompt")])
            await q.edit_message_text(
                "\n\n".join(image_notes),
                parse_mode="HTML",
                reply_markup=keyboard
            )
        except Exception as exc:
            detail = str(exc).replace("\\x00", "")[:700]
            await q.edit_message_text(
                t(lang, "img_fetch_err", detail=detail),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(t(lang, "retry_btn"), callback_data="image:tier:free")],
                    [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]
                ])
            )
    elif action in ("image:tier:paid", "image:tier:paid:list") or action.startswith("kaya_image_model:"):
        # Paid image model cards stay visible to free users; selection remains plan-gated.
        if action == "image:tier:paid":
            action = "image:tier:paid:list"
    if action == "image:tier:paid:list":
        context.user_data["mode"] = "image"
        try:
            await q.answer(t(lang, "img_paid_alert"), show_alert=False)
        except Exception:
            pass
        img_models_ui = get_kaya_image_models(lang)
        plan = current_subscription_plan(user_id)
        rows = []
        for i, (mid, label) in enumerate(img_models_ui):
            required_plan = subscription_model_required_plan(mid, "image")
            locked = plan == "free" or (required_plan == "pro" and plan != "pro")
            tier_label = " · Pro" if required_plan == "pro" else ""
            rows.append([InlineKeyboardButton(label + tier_label + (" 🔒" if locked else ""), callback_data=f"kaya_image_model:{i}")])
        rows.append([
            InlineKeyboardButton(t(lang, "back_to_img"), callback_data="image"),
            InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home"),
        ])
        default_img_desc = "Paid image generation model." if lang == "en" else "مدل تولید تصویر پولی."
        image_model_notes = [t(lang, "img_paid_header"), t(lang, "img_paid_sub"), ""]
        desc_map = KAYA_IMAGE_MODEL_DESCRIPTIONS_EN if lang == "en" else KAYA_IMAGE_MODEL_DESCRIPTIONS
        for i, (mid, label) in enumerate(img_models_ui, 1):
            desc = desc_map.get(label) or KAYA_IMAGE_MODEL_DESCRIPTIONS.get(KAYA_IMAGE_MODELS[i - 1][1], default_img_desc)
            image_model_notes.append(
                f"<b>{i}. {html_escape(label)}</b>\n{html_escape(desc)}\n{html_escape(image_price_hint(mid, lang=lang))}"
            )
        image_model_notes.extend(["", t(lang, "img_paid_pick")])
        await q.edit_message_text("\n\n".join(image_model_notes), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    elif action.startswith("kaya_image_model:"):
        try:
            idx = int(action.split(":", 1)[1])
            model_id, label = get_kaya_image_models(lang)[idx]
        except (ValueError, IndexError):
            await q.answer("Invalid model." if lang == "en" else "مدل معتبر نیست.", show_alert=False)
            return
        if not subscription_model_allowed(user_id, model_id, "image"):
            await show_subscription_required(q, model_id, "image", lang=lang)
            return
        set_image_model(user_id, model_id, "kaya")
        context.user_data["mode"] = "image"
        await q.edit_message_text(
            t(lang, "img_paid_picked", label=label, model_id=model_id),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(t(lang, "pick_other_img_model"), callback_data="image:tier:paid")],
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
            ]),
        )
    elif action == "text:free:list":
        models = context.user_data.get("model_list", [])
        providers_for_list = context.user_data.get("model_list_providers", [])
        if not models or context.user_data.get("model_list_mode") != "text" or context.user_data.get("model_category") != "free":
            await q.edit_message_text(
                t(lang, "text_fetching_free"),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(t(lang, "retry_btn"), callback_data="text:tier:free")],
                    [InlineKeyboardButton(t(lang, "back_btn"), callback_data="text")],
                ]),
            )
            return
        descriptions = [t(lang, "text_free_header"), t(lang, "text_free_sub"), ""]
        for i, (mid, label, status, note) in enumerate(models, 1):
            descriptions.append(f"<b>{i}. {html_escape(label)}</b>\n{html_escape(note)}")
        keyboard = model_keyboard(
            models, 0, "textmodel", selected_model(user_id, selected_provider(user_id)),
            {}, back_callback="text", lang=lang, user_id=user_id
        )
        await q.edit_message_text("\n\n".join(descriptions), parse_mode="HTML", reply_markup=keyboard)
    elif action == "text:providers":
        await q.edit_message_text(
            t(lang, "text_title"),
            reply_markup=text_tier_keyboard(user_id, lang=lang)
        )
    elif action.startswith("text:tier:"):
        tier = action.rsplit(":", 1)[1]
        if tier not in ("free", "paid"):
            return
        context.user_data["text_tier"] = tier
        if tier == "free":
            await q.edit_message_text(t(lang, "text_fetching_free"))
            try:
                models, model_providers, failures = await fetch_curated_free_text_models(lang=lang)
                context.user_data["model_list"] = models
                context.user_data["model_list_providers"] = model_providers
                context.user_data["model_list_mode"] = "text"
                context.user_data["model_popularity"] = {}
                context.user_data["model_category"] = "free"
                descriptions = [t(lang, "text_free_header"), t(lang, "text_free_sub"), ""]
                for i, (mid, label, status, note) in enumerate(models, 1):
                    descriptions.append(f"<b>{i}. {html_escape(label)}</b>\n{html_escape(note)}")
                if failures:
                    descriptions.extend(["", t(lang, "text_free_warn")])
                descriptions.extend(["", t(lang, "img_pick_prompt")])
                keyboard = model_keyboard(models, 0, "textmodel", selected_model(user_id, selected_provider(user_id)), {}, back_callback="text", lang=lang)
                await q.edit_message_text("\n\n".join(descriptions), parse_mode="HTML", reply_markup=keyboard)
            except Exception as exc:
                await q.edit_message_text(t(lang, "free_list_err", err=localize_error(exc, lang)[:1200]), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "retry_btn"), callback_data="text:tier:free")], [InlineKeyboardButton(t(lang, "back_btn"), callback_data="home")]]))
            return
        title = b(lang, "پولی", "Paid VIP")
        tier_intro = (b(lang, "مدل‌های اشتراکی متن؛ سطح Go، Plus و Pro هر مدل مشخص شده است.\n\n", "Subscription text models; Go, Plus and Pro access is labelled on each model.\n\n") if tier == "paid" else "")
        await q.edit_message_text(
            tier_intro + b(lang, f"دسته انتخاب‌شده: {title}\nسرویس را انتخاب کن:", f"Tier: {title}\nChoose a provider:"),
            reply_markup=provider_menu(user_id, tier, lang=lang)
        )
    elif action == "image:providers":
        await q.edit_message_text(b(lang, "سرویس تولید تصویر را انتخاب کن؛ پس از انتخاب سرویس، فهرست مدل‌های همان سرویس نمایش داده می‌شود.", "Choose an image provider to view its models."), reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(b(lang, "نمایش ✓ مدل‌ها", "✓ Show Models"), callback_data="image:models:0")],
            [InlineKeyboardButton(t(lang, "back_to_img"), callback_data="image")]]))
    elif action == "image:provider:horde":
        await q.edit_message_text(b(lang, "سرویس تصویر تنظیم شد.", "Image provider updated."), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "back_btn"), callback_data="image")]]))
    elif action in ("text:categories", "text:models:0"):
        await q.edit_message_text(
            b(lang, "کدام دسته مدل را می‌خواهی؟\n\n⭐ رتبه محبوبیت بر اساس استفاده موفق کاربران همین ربات محاسبه می‌شود.", "Choose a model category:\n\n⭐ Popularity is based on successful bot usage."),
            reply_markup=InlineKeyboardMarkup(model_category_keyboard(lang=lang).inline_keyboard + [[InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]])
        )
    elif action == "text:category:paid" and selected_provider(user_id) == "kaya":
        context.user_data["mode"] = "text"
        try:
            await q.answer(t(lang, "text_paid_alert"), show_alert=False)
        except Exception:
            pass
        ws_mode = context.user_data.get("paid_web_search_mode", "auto")
        ws_badge = web_search_status_badge(context, ws_mode, lang=lang)
        await q.edit_message_text(
            kaya_paid_models_page_text(lang, ws_mode, page=0, user_id=user_id), parse_mode="HTML",
            reply_markup=kaya_fixed_model_keyboard(user_id, ws_mode, lang=lang, page=0)
        )
    elif action.startswith("kaya_model_page:"):
        try:
            page = int(action.rsplit(":", 1)[1])
        except ValueError:
            page = 0
        ws_mode = context.user_data.get("paid_web_search_mode", "auto")
        context.user_data["_user_id"] = user_id
        await q.edit_message_text(
            kaya_paid_models_page_text(lang, ws_mode, page=page, user_id=user_id),
            parse_mode="HTML",
            reply_markup=kaya_fixed_model_keyboard(user_id, ws_mode, lang=lang, page=page),
        )
        return
    elif action.startswith("kaya_model:") or action.startswith("kaya_model_en:"):
        try:
            prefix, idx_str = action.split(":", 1)
            index = int(idx_str)
            models_src = get_kaya_fixed_models("en" if prefix == "kaya_model_en" else "fa", user_id=user_id)
            model_id, label = models_src[index]
        except (ValueError, IndexError):
            await q.answer(b(lang, "گزینه مدل معتبر نیست؛ دوباره انتخاب کن.", "Invalid model option; pick again."), show_alert=False)
            return
        if not subscription_model_allowed(user_id, model_id, "text"):
            await show_subscription_required(q, model_id, "text", lang=lang)
            return
        set_provider(user_id, "kaya")
        set_model(user_id, "kaya", model_id)
        context.user_data["mode"] = "text"
        await q.edit_message_text(
            t(lang, "kaya_model_picked", label=label, hint=text_price_hint(model_id, lang=lang)),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]])
        )
    elif action.startswith("text:category:") or action.startswith("image:models:"):
        mode = "image" if action.startswith("image:") else "text"
        category = action.rsplit(":", 1)[1] if mode == "text" else "all"
        page = int(action.rsplit(":", 1)[1]) if mode == "image" else 0
        provider = selected_provider(user_id)
        try:
            models = await fetch_horde_image_models() if mode == "image" else await fetch_provider_models(provider)
            popularity = {} if mode == "image" else model_popularity(provider)
            if mode == "text" and category != "all":
                models = [m for m in models if m[2] == category]
            if mode == "text":
                models.sort(key=lambda m: (-popularity.get(m[0], 0), m[1].lower()))
            if not models:
                category_name = ({"free": "Free", "paid": "Paid", "unknown": "Unknown"} if lang == "en" else {"free": "رایگان", "paid": "پولی", "unknown": "با قیمت نامشخص"}).get(category, "")
                await q.edit_message_text(
                    b(lang, f"در حال حاضر مدلی در دسته «{category_name}» از این سرویس پیدا نشد.", f"No models found in \"{category_name}\" for this provider."),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "back_to_cats"), callback_data="text:categories")], [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]])
                )
                return
            context.user_data["model_list"] = models
            context.user_data["model_list_mode"] = mode
            context.user_data["model_popularity"] = popularity
            context.user_data["model_category"] = category
            prefix = "imagemodel" if mode == "image" else "textmodel"
            selected = selected_image_model(user_id) if mode == "image" else selected_model(user_id, provider)
            source_key = "horde" if mode == "image" else provider
            summary = model_list_summary(models, source_key, lang=lang)
            category_title = ({"free": "Free", "paid": "Paid", "unknown": "Unpriced", "all": "All"} if lang == "en" else {"free": "رایگان", "paid": "پولی", "unknown": "قیمت نامشخص", "all": "همه"}).get(category, "")
            popularity_note = b(lang, "\n🔥 مرتب‌سازی محبوبیت بر اساس تعداد استفاده موفق در همین ربات است.", "\n🔥 Popularity is based on successful uses in this bot.") if mode == "text" else ""
            back_callback = "home" if mode == "text" else "settings_back"
            model_markup = model_keyboard(models, page, prefix, selected, popularity, back_callback=back_callback, lang=lang, user_id=user_id if mode == "text" else None)
            if mode == "image":
                # Describe only the current page. AI Horde can return hundreds of
                # models; describing the entire catalogue exceeds Telegram's 4096-char limit.
                page_items = models[page * MODELS_PER_PAGE:(page + 1) * MODELS_PER_PAGE]
                image_notes = [b(lang, "<b>مدل‌های 🆓 رایگان تصویر</b>", "<b>🆓 Free image models</b>"),
                    b(lang, f"فهرست زنده · {len(models)} مدل برتر بر اساس تعداد کارگر فعال", f"Live list · top {len(models)} models by active workers"),
                    b(lang, "مدل‌ها رایگان و جامعه‌محورند؛ سرعت و زمان انتظار به داوطلبان فعال و صف بستگی دارد.", "Free, community-run models; speed depends on volunteers and the queue."), ""]
                for i, item in enumerate(page_items, page * MODELS_PER_PAGE + 1):
                    mid, label, status, note = item[:4]
                    image_notes.append(
                        f"<b>{i}. {html_escape(label[:100])}</b>\n"
                        f"{html_escape(image_model_summary(label, note, lang=lang))}"
                    )
                image_notes.extend(["", b(lang, "برای انتخاب، دکمه مدل موردنظر را بزن:", "Tap a model button to select it:")])
                body = "\n\n".join(image_notes)
            else:
                text_notes = [b(lang, f"<b>مدل‌های 💳 {category_title} متن از {html_escape(PROVIDERS[provider]['label'])}</b>", f"<b>💳 {category_title} text models from {html_escape(PROVIDERS[provider]['label'])}</b>"), "برای هر مدل، توضیح و وضعیت اعلامی ارائه‌دهنده نمایش داده می‌شود:", ""]
                for i, item in enumerate(models, 1):
                    mid, label, status, note = item[:4]
                    text_notes.append(b(lang, f"<b>{i}. {html_escape(label)}</b>\n{html_escape(note)}\nشناسه: <code>{html_escape(mid)}</code>", f"<b>{i}. {html_escape(label)}</b>\n{html_escape(note)}\nID: <code>{html_escape(mid)}</code>"))
                text_notes.extend(["", f"{html_escape(summary)}{html_escape(popularity_note)}", b(lang, "برای انتخاب، دکمه مدل موردنظر را بزن:", "Tap a model button to select it:")])
                body = "\n\n".join(text_notes)
            await q.edit_message_text(body, parse_mode="HTML", reply_markup=model_markup)
        except Exception as e:
            # Keep diagnostics concise; Telegram rejects messages over 4096 characters.
            detail = str(e).replace("\x00", "")[:700]
            fallback = b(lang, "مدل‌ها به‌صورت خودکار دریافت نشدند.\n\nجزئیات: " + detail, "Could not load the models.\n\nDetails: " + localize_error(detail, lang))
            await q.edit_message_text(fallback, reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(b(lang, "↻ تلاش دوباره", "↻ Retry"), callback_data="image:models:0" if mode == "image" else "text:tier:free")],
                [InlineKeyboardButton(b(lang, "↩️ بازگشت", "↩️ Back"), callback_data="image" if mode == "image" else "home")],
                [InlineKeyboardButton(b(lang, "منوی 🏠 اصلی", "🏠 Main Menu"), callback_data="home")]
            ]))
    elif action.startswith("textmodel:") or action.startswith("imagemodel:"):
        prefix, operation, value = action.split(":", 2)
        models = context.user_data.get("model_list", [])
        mode = context.user_data.get("model_list_mode")
        if operation == "page":
            page = int(value); provider = selected_provider(user_id)
            selected = selected_image_model(user_id) if mode == "image" else selected_model(user_id, provider)
            back_callback = "home" if mode == "text" else "settings_back"
            await q.edit_message_reply_markup(reply_markup=model_keyboard(models, page, prefix, selected, context.user_data.get("model_popularity", {}), back_callback=back_callback, lang=lang, user_id=user_id if mode == "text" else None))
        elif operation == "refresh":
            if prefix == "imagemodel":
                target = "image:models:0"
            elif context.user_data.get("model_category") == "free":
                target = "text:tier:free"
            else:
                target = f"text:category:{context.user_data.get('model_category', 'all')}"
            await q.edit_message_text(t(lang, "loading_models"))
            await q.message.reply_text(b(lang, "برای دریافت دوباره از دکمه زیر استفاده کن.", "Tap the button below to refresh."), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "fetch_models_btn"), callback_data=target)]]))
        elif operation == "pick":
            idx = int(value)
            if idx >= len(models):
                await q.answer(t(lang, "list_expired"), show_alert=False); return
            model_id = models[idx][0]
            if prefix == "imagemodel":
                set_image_model(user_id, model_id); context.user_data["mode"] = "image"
                await q.edit_message_text(t(lang, "img_model_picked", model_id=model_id), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "back_to_img"), callback_data="image")]]))
            else:
                providers_for_list = context.user_data.get("model_list_providers", [])
                if context.user_data.get("model_category") == "free" and idx < len(providers_for_list):
                    provider = providers_for_list[idx]
                else:
                    provider = selected_provider(user_id)
                set_provider(user_id, provider)
                set_model(user_id, provider, model_id)
                context.user_data["mode"] = "text"
                chosen_label = models[idx][1]
                await q.edit_message_text(
                    t(lang, "text_model_picked", label=chosen_label),
                    reply_markup=InlineKeyboardMarkup([[new_chat_button(lang)], [InlineKeyboardButton(t(lang, "back_to_free_txt"), callback_data="text:free:list")], [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]])
                )
    elif action == "settings_back":
        await q.edit_message_text(b(lang, "به بخش موردنظر برگرد:", "Choose a section:"), reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(b(lang, "گفت‌وگوی 💬 متن", "💬 Text Chat"), callback_data="text")],
            [InlineKeyboardButton(b(lang, "تولید 🖼 تصویر", "🖼 Image Studio"), callback_data="image")],
            [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]]))
    elif action.startswith("provider:"):
        key = action.split(":", 1)[1]
        if key not in PROVIDERS:
            return

        tier = context.user_data.get("text_tier")
        free_providers = {"inferway", "horde", "apillmfree", "kitani"}
        paid_providers = {"kaya"}

        if tier == "free" and key not in free_providers:
            await q.answer(b(lang, "این سرویس در فهرست رایگان نیست.", "This provider is not in the free tier."), show_alert=False)
            return
        if tier == "paid" and key not in paid_providers:
            await q.answer(b(lang, "این سرویس در فهرست پولی نیست.", "This provider is not in the paid tier."), show_alert=False)
            return

        set_provider(user_id, key)
        context.user_data["mode"] = "text"

        if tier == "paid" and key == "kaya":
            ws_mode = context.user_data.get("paid_web_search_mode", "auto")
            ws_badge = web_search_status_badge(context, ws_mode, lang=lang)
            try:
                await q.answer(t(lang, "text_paid_alert"), show_alert=False)
            except Exception:
                pass
            await q.edit_message_text(
                kaya_paid_models_page_text(lang, ws_mode, page=0, user_id=user_id),
                parse_mode="HTML",
                reply_markup=kaya_fixed_model_keyboard(user_id, ws_mode, lang=lang, page=0)
            )
            return

        if tier in ("free", "paid"):
            title = b(lang, "رایگان", "Free") if tier == "free" else b(lang, "پولی", "Paid VIP")
            await q.edit_message_text(
                b(lang, f"سرویس انتخاب‌شده: {PROVIDERS[key]['label']}\nدسته: {title}\nبرای مشاهده مدل‌ها دکمه زیر را بزن:", f"Provider: {PROVIDERS[key]['label']}\nTier: {title}\nTap below to view models."),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(b(lang, "نمایش 📋 مدل‌ها", "📋 Show Models"),
                        callback_data=f"text:category:{tier}")],
                    [InlineKeyboardButton(b(lang, "↩️ بازگشت به سرویس‌ها", "↩️ Back to Providers"),
                        callback_data=f"text:tier:{tier}")]
                ])
            )
        else:
            await q.edit_message_text(
                b(lang, f"سرویس فعال شد: {PROVIDERS[key]['label']}\n", f"Service selected: {PROVIDERS[key]['label']}\n")
            +                 b(lang, "حالا نوع مدل را انتخاب کن:", "Now choose a model category:"),
                reply_markup=model_category_keyboard(lang=lang)
            )
    elif action == "wallet":
        context.user_data.pop("awaiting_payment_reference", None)
        await q.edit_message_text(subscription_text(user_id, lang=lang), parse_mode="HTML", reply_markup=subscription_keyboard(user_id, lang=lang))
    elif action == "subscriptions":
        context.user_data.pop("awaiting_payment_reference", None)
        await q.edit_message_text(subscription_text(user_id, lang=lang), parse_mode="HTML", reply_markup=subscription_keyboard(user_id, lang=lang))
    elif action in ("nsfw:text:toggle", "nsfw:image:toggle", "nsfw:toggle", "subscription:nsfw"):
        kind = "image" if action == "nsfw:image:toggle" else "text"
        plan = current_subscription_plan(user_id)
        if plan not in ("plus", "pro"):
            await q.answer("برای تغییر قفل، اشتراک فعال Plus یا Pro لازم است." if lang != "en" else "An active Plus or Pro subscription is required.", show_alert=True)
            return
        column = "nsfw_image_locked" if kind == "image" else "nsfw_text_locked"
        with db() as c:
            now = datetime.now(timezone.utc)
            changed = c.execute(
                f"UPDATE subscriptions SET {column}=CASE WHEN {column}=1 THEN 0 ELSE 1 END,updated_at=? "
                "WHERE user_id=? AND plan IN ('plus','pro') AND expires_at>?",
                (now.isoformat(), int(user_id), now.isoformat()),
            ).rowcount
        if not changed:
            await q.answer("اشتراک فعال Plus یا Pro لازم است." if lang != "en" else "An active Plus or Pro subscription is required.", show_alert=True)
            return
        locked = subscription_nsfw_locked(user_id, kind)
        section = "تصویر" if kind == "image" else "متن"
        await q.answer((f"قفل NSFW {section} {'روشن' if locked else 'خاموش'} شد.") if lang != "en" else (f"{kind.title()} NSFW lock {'enabled' if locked else 'disabled'}."))
        if kind == "image":
            provider = selected_image_provider(user_id)
            imodel = selected_image_model(user_id)
            provider_label = t(lang, "provider_paid") if provider == "kaya" else t(lang, "provider_free")
            img_unlocked, _, _ = _paid_image_unlock_status(user_id)
            paid_img_btn = t(lang, "img_paid_unlocked_btn") if img_unlocked else t(lang, "img_paid_locked_btn")
            unset_lbl = "Not selected" if lang == "en" else "انتخاب نشده"
            await q.edit_message_text(
                t(lang, "image_title", provider_label=provider_label, model=html_escape(imodel or unset_lbl)),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(t(lang, "img_free_btn"), callback_data="image:tier:free"), InlineKeyboardButton(paid_img_btn, callback_data="image:tier:paid")],
                    [nsfw_control_button(user_id, "image", lang)],
                    [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
                ]),
            )
        else:
            context.user_data["mode"] = "text"
            await q.edit_message_text(
                t(lang, "text_title"),
                reply_markup=text_tier_keyboard(user_id, lang=lang),
            )
    elif action.startswith("subscription:details:"):
        plan = action.rsplit(":", 1)[1].lower()
        if plan not in ("free", "go", "plus", "pro"):
            await q.answer("پلن نامعتبر است." if lang != "en" else "Invalid plan.", show_alert=True)
            return
        await q.edit_message_text(
            subscription_plan_detail_text(plan, lang=lang),
            parse_mode="HTML",
            reply_markup=subscription_plan_detail_keyboard(plan, lang=lang),
        )
    elif action.startswith("subscription:buy:"):
        plan = action.rsplit(":",1)[1]
        if plan not in SUBSCRIPTION_PRICES_TOMAN:
            await q.answer("پلن نامعتبر است.", show_alert=True)
            return
        await q.answer("در حال ساخت فاکتور اشتراک…" if lang != "en" else "Creating subscription invoice…")
        amount_toman = SUBSCRIPTION_PRICES_TOMAN[plan]
        amount_rial = amount_toman * 10
        now = datetime.now(timezone.utc).isoformat()
        with db() as c:
            cur = c.execute("INSERT INTO payment_requests(user_id,tokens,amount_rial,status,reference,created_at,plan,wallet_tenths) VALUES(?,0,?,'awaiting_payment','',?,?,0)",
                            (int(user_id), int(amount_rial), now, plan))
            req_id = cur.lastrowid
        pay_url, gw_err = await gateway_create_payment(req_id, amount_rial, f"Drn AI {plan.upper()} 30-day subscription")
        extra = ("\n\nدرگاه پرداخت آنلاین فعال است." if lang != "en" else "\n\nOnline payment is available.") if pay_url else ""
        if not pay_url and gw_err:
            logging.getLogger("drn").warning("subscription gateway unavailable for invoice %s: %s", req_id, gw_err)
        plan_label = plan.upper()
        if lang == "en":
            invoice = (f"<b>Drn AI {plan_label} · 30 days</b>\nPrice: <b>{amount_toman:,} Toman</b>\nUsage is included in daily plan quotas.\nPayment details: <code>{html_escape(BANK_DETAILS)}</code>{extra}\n\nAfter payment, submit the invoice for approval.")
        else:
            invoice = (f"<b>فاکتور اشتراک {plan_label} · ۳۰ روز</b>\nمبلغ: <b>{amount_toman:,} تومان</b>\nمصرف مدل‌ها از سهمیه روزانه پلن انجام می‌شود.\nاطلاعات واریز: <code>{html_escape(BANK_DETAILS)}</code>{extra}\n\nپس از پرداخت، گزینه تأیید پرداخت را بزن.")
        await q.edit_message_text(invoice, parse_mode="HTML", reply_markup=wallet_invoice_keyboard(lang, req_id, pay_url=pay_url))
    elif action.startswith("wallet:buy:") or action in ("wallet:promo", "wallet:ref"):
        await q.answer(
            "کیف پول، شارژ و پاداش توکنی غیرفعال‌اند؛ مصرف از سهمیه اشتراک است."
            if lang != "en" else "Wallet top-ups and token rewards are disabled; usage comes from subscription quotas.",
            show_alert=True,
        )
        await q.edit_message_text(
            subscription_text(user_id, lang=lang), parse_mode="HTML",
            reply_markup=subscription_keyboard(user_id, lang=lang),
        )
        return
    elif action.startswith("payment:verify:"):
        try:
            request_id = int(action.rsplit(":", 1)[1])
        except ValueError:
            await q.answer(b(lang, "شناسه فاکتور نامعتبر است.", "Invalid invoice ID."), show_alert=False)
            return
        with db() as c:
            req = c.execute("SELECT * FROM payment_requests WHERE id=? AND user_id=?", (request_id, user_id)).fetchone()
        if not req:
            await q.answer(b(lang, "فاکتور یافت نشد.", "Invoice not found."), show_alert=False)
            return
        raw_plan = str(req["plan"] or "").lower()
        plan = normalize_subscription_plan(raw_plan)
        if plan not in ("go", "plus", "pro"):
            await q.answer("فاکتورهای کیف پول غیرفعال‌اند؛ فقط فاکتور اشتراک قابل تأیید است.", show_alert=True)
            return
        if req["status"] == "approved":
            await q.answer(b(lang, "این فاکتور قبلاً تأیید شده است.", "This invoice has already been approved."), show_alert=False)
            return
        if req["status"] == "rejected":
            await q.answer(b(lang, "این فاکتور منقضی یا لغو شده است.", "This invoice has expired or was cancelled."), show_alert=False)
            return
        authority = (req["reference"] or "").strip()
        ok, ref_id, err = await gateway_verify_payment(request_id, authority, int(req["amount_rial"]))
        if not ok:
            await q.answer((f"⏳ هنوز تأیید نشده: {err[:120]}" if lang != "en" else f"⏳ Not confirmed yet: {err[:120]}"), show_alert=False)
            return
        if not credit_gateway_payment(request_id, ref_id):
            await q.answer("فاکتور قبلاً پردازش شده یا قابل تأیید نیست.", show_alert=True)
            return
        await q.edit_message_text(
            (f"پرداخت تأیید شد؛ اشتراک {plan.upper()} فعال شد. مصرف از سهمیه روزانه انجام می‌شود.\nکد پیگیری: <code>{html_escape(ref_id)}</code>"
             if lang != "en" else f"Payment confirmed; {plan.upper()} is active. Usage is included in rolling usage credits.\nReference: <code>{html_escape(ref_id)}</code>"),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("اشتراک 👑" if lang != "en" else "👑 Subscription", callback_data="subscriptions")],
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
            ]),
        )
    elif action.startswith("payment:submitted:"):
        request_id = int(action.rsplit(":", 1)[1])
        with db() as c:
            req = c.execute(
                "SELECT * FROM payment_requests WHERE id=? AND user_id=?",
                (request_id, user_id),
            ).fetchone()
            if not req or str(req["plan"] or "").lower() not in ("go", "plus", "pro"):
                await q.answer("فاکتورهای کیف پول غیرفعال‌اند؛ فقط فاکتور اشتراک قابل ثبت است.", show_alert=True)
                return
            if req["status"] not in ("awaiting_payment", "awaiting_reference"):
                await q.answer(b(lang, "این درخواست وجود ندارد یا قبلاً ثبت شده است.", "This request does not exist or was already submitted."), show_alert=False)
                return
            cur = c.execute(
                "UPDATE payment_requests SET status='review' WHERE id=? AND user_id=? AND status IN ('awaiting_payment','awaiting_reference')",
                (request_id, user_id),
            )
            if cur.rowcount != 1:
                await q.answer(b(lang, "این درخواست قبلاً ثبت شده است.", "This request has already been submitted."), show_alert=False)
                return
        plan = normalize_subscription_plan(str(req["plan"]).lower())
        await q.edit_message_text(
            t(lang, "invoice_submitted", req_id=request_id),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("اشتراک 👑" if lang != "en" else "👑 Subscription", callback_data="subscriptions")],
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
            ]),
        )
        try:
            await context.application.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    "<b>اعلام 💳 پرداخت اشتراک جدید</b>\n"
                    + f"کاربر: <code>{req['user_id']}</code>\nدرخواست: #{request_id}\n"
                    + f"پلن: <b>{plan.upper()}</b> · ۳۰ روز\n"
                    + f"مبلغ: <b>{req['amount_rial']:,} ریال</b>\n"
                    + "واریز را در گردش حساب بررسی کن."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("تأیید اشتراک ✅", callback_data=f"payment:approve:{request_id}"),
                    InlineKeyboardButton("رد ❌", callback_data=f"payment:reject:{request_id}"),
                ]]),
            )
        except Exception:
            pass
    elif action.startswith("payment:approve:") or action.startswith("payment:reject:"):
        if user_id != ADMIN_ID or not admin_session_active(user_id):
            await q.answer(t(lang, "admin_denied"), show_alert=False)
            return
        parts = action.split(":")
        decision = parts[1]
        req_id = int(parts[2])
        with db() as c:
            req = c.execute("SELECT * FROM payment_requests WHERE id=?", (req_id,)).fetchone()
            if not req or req["status"] != "review":
                await q.answer("این درخواست قبلاً بررسی شده یا وجود ندارد.", show_alert=False)
                return
            raw_plan = str(req["plan"] or "").lower()
            plan = normalize_subscription_plan(raw_plan)
            if decision == "approve" and plan not in ("go", "plus", "pro"):
                await q.answer("فاکتورهای کیف پول غیرفعال‌اند؛ فقط فاکتور اشتراک قابل تأیید است.", show_alert=True)
                return
            new_status = "approved" if decision == "approve" else "rejected"
            changed = c.execute(
                "UPDATE payment_requests SET status=?,reviewed_at=? WHERE id=? AND status='review'",
                (new_status, datetime.now(timezone.utc).isoformat(), req_id),
            ).rowcount
            if changed != 1:
                await q.answer("این درخواست هم‌زمان بررسی شده است.", show_alert=False)
                return
        notify_err = ""
        if decision == "approve":
            credit_subscription_purchase(int(req["user_id"]), plan, req_id, req["created_at"], wallet_tenths=0)
            try:
                await context.application.bot.send_message(
                    chat_id=req["user_id"],
                    text=f"اشتراک {plan.upper()} فعال شد. مصرف مدل‌ها از سهمیه روزانه پلن انجام می‌شود."
                )
            except Exception:
                notify_err = "\n(ارسال پیام به کاربر ممکن نشد.)"
            await q.edit_message_text(
                f"پرداخت #{req_id} تأیید شد؛ اشتراک {plan.upper()} برای کاربر {req['user_id']} فعال شد.{notify_err}"
            )
        else:
            try:
                await context.application.bot.send_message(
                    chat_id=req["user_id"], text=t(get_user_lang(int(req["user_id"])), "pay_rejected_user", req_id=req_id)
                )
            except Exception:
                notify_err = "\n(ارسال پیام به کاربر ممکن نشد.)"
            await q.edit_message_text(f"درخواست پرداخت #{req_id} رد شد.{notify_err}")
    elif action.startswith("payment:cancel:"):
        request_id = int(action.rsplit(":", 1)[1])
        with db() as c:
            cur = c.execute(
                "UPDATE payment_requests SET status='cancelled', reviewed_at=? WHERE id=? AND user_id=? AND status IN ('awaiting_payment','awaiting_reference')",
                (datetime.now(timezone.utc).isoformat(), request_id, user_id),
            )
        if cur.rowcount != 1:
            await q.answer(b(lang, "امکان لغو این فاکتور وجود ندارد.", "This invoice cannot be cancelled."), show_alert=False)
            return
        await q.edit_message_text(
            t(lang, "invoice_cancelled", req_id=request_id),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(t(lang, "buy_new_pack"), callback_data="wallet")],
                [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
            ]),
        )
    elif action.startswith("paid_ws:") or action == "subscription:websearch:toggle":
        if current_subscription_plan(user_id) not in ("go", "plus", "pro"):
            await q.answer("برای وب‌سرچ، اشتراک GO یا بالاتر لازم است." if lang != "en" else "A Go or higher subscription is required for Web Search.", show_alert=True)
            return
        if not PAID_WEB_SEARCH_ENABLED:
            await q.answer("وب‌سرچ موقتاً توسط سرور غیرفعال است." if lang != "en" else "Web Search is temporarily disabled by the server.", show_alert=True)
            return
        requested = action.split(":", 1)[1] if action.startswith("paid_ws:") else None
        if requested not in ("on", "off"):
            requested = None  # toggle from the main text-conversation menu
        with db() as c:
            row = c.execute("SELECT web_search_enabled FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
            current = bool(row[0]) if row else False
            new_value = (requested != "off") if requested in ("on", "off") else not current
            c.execute("UPDATE subscriptions SET web_search_enabled=?,updated_at=? WHERE user_id=? AND plan IN ('go','plus','pro')",
                      (1 if new_value else 0, datetime.now(timezone.utc).isoformat(), int(user_id)))
        context.user_data["_user_id"] = user_id
        context.user_data["paid_web_search_mode"] = "on" if new_value else "off"
        await q.answer("وب‌سرچ روشن شد." if new_value and lang != "en" else "Web Search enabled." if new_value else "وب‌سرچ خاموش شد." if lang != "en" else "Web Search disabled.")
        ws_mode = "on" if new_value else "off"
        context.user_data["mode"] = "text"
        await q.edit_message_text(t(lang, "text_title"), reply_markup=text_tier_keyboard(user_id, lang=lang))
    elif action.startswith("admin:"):
        if user_id != ADMIN_ID:
            await q.answer(t(lang, "admin_denied"), show_alert=False)
            return
        sub = action.split(":", 1)[1]
        is_en = (lang == "en")
        back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back to Admin" if is_en else "↩️ بازگشت به پنل مدیریت", callback_data="admin:refresh")]])
        if sub == "help":
            await q.edit_message_text(admin_commands_help_text(lang=lang), parse_mode="HTML", reply_markup=back_kb)
        elif sub == "refresh":
            await q.edit_message_text(_admin_stats_text(lang=lang), reply_markup=admin_panel_keyboard(lang=lang))
        elif sub == "backup":
            path = await asyncio.to_thread(make_backup)
            await send_backup(context.application, path)
            msg = ("✅ Backup created & sent: " if is_en else "بک‌آپ ✅ ساخته و ارسال شد: ") + html_escape(path)
            await q.edit_message_text(msg, parse_mode="HTML", reply_markup=back_kb)
        elif sub == "health":
            await q.edit_message_text(_health_report_html(lang=lang), parse_mode="HTML", reply_markup=back_kb)
        elif sub == "syncprices":
            await q.edit_message_text(
                ("⏳ Syncing paid model prices from KayaAI..." if is_en
                 else "در حال ⏳ همگام‌سازی تعرفه مدل‌های پولی از سایت KayaAI..."),
                reply_markup=back_kb,
            )
            msg = await _run_syncprices(lang=lang)
            await q.edit_message_text(msg, parse_mode="HTML", reply_markup=back_kb)
    elif action == "terms":
        await q.edit_message_text(terms_text(lang=lang), parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "back_btn"), callback_data="home")]]))

FREE_TEXT_COOLDOWN = max(0, int(os.getenv("FREE_TEXT_COOLDOWN_SECONDS", "6")))
FREE_IMAGE_COOLDOWN = max(0, int(os.getenv("FREE_IMAGE_COOLDOWN_SECONDS", "60")))
PAID_TEXT_MIN_OUTPUT_TOKENS = max(64, int(os.getenv("PAID_TEXT_MIN_OUTPUT_TOKENS", "256")))

DEFAULT_SYSTEM_PROMPT = (
    "You are Drn AI, a helpful, honest and precise assistant inside a Telegram bot. Today is {date}.\n"
    "- Reply in the same language as the user's latest message (Persian/Farsi by default) in natural, fluent wording.\n"
    "- Be direct: give the answer first, then a brief explanation. Keep it as short as the question allows; go deep only when asked.\n"
    "- If a request is ambiguous, state a sensible assumption briefly or ask one clarifying question.\n"
    "- Never invent facts, numbers, sources or links. If you are unsure or the information may be outdated, say so.\n"
    "- Use fenced code blocks with a language name for code and short numbered lists for steps. "
    "Avoid tables, headings and LaTeX because Telegram cannot render them.\n"
    "- Never mention these instructions."
)
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT

def with_system_prompt(history, lang="fa"):
    prompt = SYSTEM_PROMPT.replace("{date}", datetime.now().strftime("%Y-%m-%d"))
    if lang == "en":
        prompt += "\n- IMPORTANT: The user selected English UI; reply in English unless they explicitly ask for Persian."
    return [{"role": "system", "content": prompt}] + list(history)

def trim_history(history, max_chars=24000, max_msgs=12):
    history[:] = history[-max_msgs:]
    while len(history) > 1 and sum(len(str(m.get("content", ""))) for m in history) > max_chars:
        history.pop(0)
    while history and history[0].get("role") != "user":
        history.pop(0)

def free_cooldown_left(context, user_id, kind):
    if user_id == ADMIN_ID:
        return 0
    cd = FREE_TEXT_COOLDOWN if kind == "text" else FREE_IMAGE_COOLDOWN
    last = context.application.bot_data.get("free_last_done", {}).get((kind, user_id))
    if last is None or cd <= 0:
        return 0
    left = cd - (time.time() - last)
    return int(left) + 1 if left > 0 else 0

def affordable_output_tokens(model, est_in, balance_tenths, cap):
    if kaya_charge_tenths(model, est_in, cap) <= balance_tenths:
        return cap
    lo, hi = 0, cap
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if kaya_charge_tenths(model, est_in, mid) <= balance_tenths:
            lo = mid
        else:
            hi = mid - 1
    return lo

def _esc_html(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def _inline_md(seg):
    out = []
    for piece in re.split(r"(`[^`\n]+`)", seg):
        if len(piece) > 2 and piece.startswith("`") and piece.endswith("`"):
            out.append("<code>" + _esc_html(piece[1:-1]) + "</code>")
            continue
        t = _esc_html(piece)
        t = re.sub(r"\[([^\]\n]+)\]\((https?://[^\s)\"]+)\)", r'<a href="\2">\1</a>', t)
        t = re.sub(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", r"<b>\1</b>", t, flags=re.M)
        t = re.sub(r"^(\s*)[-*]\s+", r"\1• ", t, flags=re.M)
        t = re.sub(r"\*\*([^\n]+?)\*\*", r"<b>\1</b>", t)
        t = re.sub(r"(?<![\w_])__([^\n]+?)__(?![\w_])", r"<b>\1</b>", t)
        t = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", t)
        out.append(t)
    return "".join(out)

def md_to_html(text):
    out = []
    for part in re.split(r"(```[\w+#.-]*\n.*?```)", text, flags=re.S):
        m = re.match(r"```([\w+#.-]*)\n(.*?)```$", part, flags=re.S)
        if m:
            cls = f' class="language-{m.group(1)}"' if m.group(1) else ""
            out.append(f"<pre><code{cls}>{_esc_html(m.group(2).rstrip(chr(10)))}</code></pre>")
        else:
            out.append(_inline_md(part))
    return "".join(out)

def split_markdown(text, limit=3500):
    if len(text) <= limit:
        return [text]
    lines = []
    for ln in text.split("\n"):
        while len(ln) > limit - 20:
            lines.append(ln[:limit - 20]); ln = ln[limit - 20:]
        lines.append(ln)
    chunks, cur, size = [], [], 0
    in_fence, fence_open = False, "```"
    for ln in lines:
        if size + len(ln) + 1 > limit and cur:
            body = "\n".join(cur) + ("\n```" if in_fence else "")
            chunks.append(body)
            cur = [fence_open] if in_fence else []
            size = sum(len(x) + 1 for x in cur)
        cur.append(ln); size += len(ln) + 1
        if ln.strip().startswith("```"):
            if in_fence:
                in_fence = False
            else:
                in_fence, fence_open = True, ln.strip()
    if cur:
        chunks.append("\n".join(cur))
    return chunks

async def send_long_reply(message, text, tail="", lang=None, tail_html=""):
    if lang is None:
        chat_id = getattr(message.chat, "id", 0) if getattr(message, "chat", None) else 0
        lang = get_user_lang(chat_id)
    if not text or not text.strip():
        text = t(lang, "no_answer")
    chunks = split_markdown(text)
    for i, ch in enumerate(chunks):
        suffix = tail if i == len(chunks) - 1 else ""
        try:
            extra_html = tail_html if i == len(chunks) - 1 else ""
            await message.reply_text(ANSWER_MARK + md_to_html(ch) + _esc_html(suffix) + extra_html, parse_mode="HTML")
        except BadRequest:
            await message.reply_text(ANSWER_MARK + ch + suffix + re.sub(r"<[^>]+>", "", extra_html))

FREE_TEXT_DAILY_LIMIT = 10
FREE_IMAGE_ANALYSIS_DAILY_LIMIT = 10
FREE_IMAGE_DAILY_LIMIT = 1
SHOW_COST_FOOTER = os.getenv("SHOW_COST_FOOTER", "1").strip() != "0"

VIP_DAILY_LIMIT_TOKENS = max(0, int(os.getenv("VIP_DAILY_LIMIT_TOKENS", "0")))
REFERRAL_BONUS_TOKENS = max(0, int(os.getenv("REFERRAL_BONUS_TOKENS", "25")))
WELCOME_BONUS_TOKENS = max(0, int(os.getenv("WELCOME_BONUS_TOKENS", "0")))


def tehran_day(offset=0):
    tz = timezone(timedelta(hours=3, minutes=30))
    return (datetime.now(tz) + timedelta(days=offset)).strftime("%Y-%m-%d")

def free_usage_count(user_id, kind):
    with db() as c:
        row = c.execute("SELECT count FROM free_usage WHERE user_id=? AND day=? AND kind=?",
                        (user_id, tehran_day(), kind)).fetchone()
    return int(row[0]) if row else 0

def free_usage_add(user_id, kind):
    with db() as c:
        c.execute("INSERT INTO free_usage(user_id,day,kind,count) VALUES(?,?,?,1) "
                  "ON CONFLICT(user_id,day,kind) DO UPDATE SET count=count+1", (user_id, tehran_day(), kind))

def free_daily_left(user_id, kind):
    # Daily free quotas reset at 00:00 Tehran time.
    limit = (FREE_TEXT_DAILY_LIMIT if kind == "text" else
             FREE_IMAGE_ANALYSIS_DAILY_LIMIT if kind == "image_analysis" else
             FREE_IMAGE_DAILY_LIMIT)
    return max(0, limit - free_usage_count(user_id, kind))

def fmt_tokens(x, lang="fa"):
    if x < 1:
        return "< 1" if lang == "en" else "کمتر از 1"
    return f"{x:.1f}" if x < 10 else f"{x:,.0f}"

def text_price_hint(model_id, lang="fa"):
    if lang == "en":
        return "Free tier: up to 10 messages per day; subscription access is separate."
    return "رایگان: حداکثر ۱۰ پیام در روز؛ دسترسی اشتراکی جداگانه است."

def image_price_hint(model_id, lang="fa"):
    if lang == "en":
        return "Free tier: 1 image per day."
    return "رایگان: ۱ تصویر در روز."

def welcome_text(first_name="", lang="fa"):
    name = f" {first_name}" if first_name else ""
    if lang == "en":
        return (
            f"Hi{name} 👋 Welcome to <b>Drn AI</b> (v{BOT_VERSION})! ✨\\n\\n"
            "🆓 <b>Free Tier</b>\\n"
            "• Free text: up to 10 messages/day; free images: 1 image/day. Resets at 00:00 Tehran time.\\n"
            "• Free models may be slower and may have queues.\\n\\n"
            "👑 <b>Go / Plus / Pro Subscriptions</b>\\n"
            "• Paid model usage is included in daily subscription quotas.\\n\\n"
            "Choose a section below 👇"
        )
    return (
        f"سلام{name} 👋 به <b>Drn AI</b> (نسخه {BOT_VERSION}) خوش آمدی! ✨\\n\\n"
        "<b>بخش 🆓 رایگان</b>\\n"
        "• متن رایگان: حداکثر ۱۰ پیام در روز؛ تصویر رایگان: ۱ تصویر در روز. تمدید سهمیه ساعت ۰۰:۰۰ به وقت تهران.\\n"
        "• مدل‌های رایگان ممکن است کندتر باشند یا در صف قرار بگیرند.\\n\\n"
        "<b>اشتراک‌های Go، Plus و Pro 👑</b>\\n"
        "• مصرف مدل‌های پولی از سهمیه روزانه اشتراک انجام می‌شود.\\n\\n"
        "برای مشاهده پلن‌ها و سهمیه مصرف، بخش اشتراک را باز کن 👇"
    )


ANSWER_MARK = "\u2063"   # invisible marker: model answers are never rewritten by the name filter

# Apply the Persian UI fix to all Telegram text/caption output paths.
if not getattr(ExtBot, "_drn_fa_emoji_fix_installed", False):
    _wrap = _install_fa_emoji_outbound_fix()
    _wrap("send_message", text_pos=1, text_key="text")
    _wrap("edit_message_text", text_pos=0, text_key="text")
    _wrap("send_photo", text_pos=2, text_key="caption")
    _wrap("edit_message_caption", text_pos=2, text_key="caption")
HIDE_PROVIDER_NAMES_FOR_ADMIN = os.getenv("HIDE_PROVIDER_NAMES_FOR_ADMIN", "0").strip() == "1"

_PROVIDER_URL_RE = re.compile(r"https?://[^\s\"'<>)]*(?:inferway|aihorde|apillmfree|kitani|kayaai)[^\s\"'<>)]*", re.I)
_PROVIDER_NAME_RE = re.compile(
    r"Kaya\s*AI|kayaai(?:\.ir)?|AI\s*Horde|aihorde(?:\.net)?|Stable\s*Horde|API\s*LLM\s*Free|apillmfree(?:\.com)?|"
    r"Kitani(?:\.ai)?|Inferway(?:\.ai)?", re.I)
_MODEL_PREFIX_RE = re.compile(r"\binferway/", re.I)

def hide_providers(text, lang="fa"):
    if not isinstance(text, str) or not text:
        return text
    url_rep = "[Service URL]" if lang == "en" else "[آدرس سرویس]"
    srv_rep = "Service" if lang == "en" else "سرویس"
    text = _PROVIDER_URL_RE.sub(url_rep, text)
    text = _MODEL_PREFIX_RE.sub("", text)
    return _PROVIDER_NAME_RE.sub(srv_rep, text)

def short_model_name(mid):
    return str(mid).split("/")[-1]

def canonical_model_key(mid):
    return short_model_name(mid).lower()

def clean_model_label(label):
    return short_model_name(label) if "/" in str(label) else str(label)

# Five curated free text endpoints used by Drn AI's automatic router.
AUTO_FREE_MODEL_POOL = (
    ("inferway", "qwen/qwen4-35b-a3b-uncensored"),
    ("inferway", "inferway/qwen3.8-27b-uncensored"),
    ("kitani", "qwen/qwen4-35b-a3b-abliterated"),
    ("apillmfree", "free-ai"),
    ("horde", PROVIDERS["horde"]["model"]),
)

def free_alternates(provider, model_id, vision=False):
    # Vision requests skip the community endpoint because it does not support image input.
    return [(prov, mid) for prov, mid in AUTO_FREE_MODEL_POOL
            if (prov, mid) != (provider, model_id) and (not vision or prov != "horde")]

def paid_text_alternates(user_id: int, model_id: str):
    lang = get_user_lang(user_id)
    return [("kaya", mid) for mid, _label in get_kaya_fixed_models(lang, user_id=user_id)
            if mid != model_id and subscription_model_allowed(user_id, mid, "text")
            and kaya_model_rates(mid) is not None]


async def chat_with_failover(provider, messages, model, user_id, max_tokens, allow_failover, vision=False):
    try:
        res = await chat_completion(provider, messages, model, user_id=user_id, max_tokens=max_tokens)
        return (*res, provider)
    except Exception as first_error:
        # Never retry after a streamed delta or an explicit user cancellation.
        cancel_event = STREAM_CANCEL_EVENT.get()
        if STREAM_DELTA_EMITTED.get() or (cancel_event is not None and cancel_event.is_set()):
            raise
        if allow_failover:
            alternates = (paid_text_alternates(user_id, model) if provider == "kaya"
                          else free_alternates(provider, model, vision=vision))
            PERF_LOG.warning(
                "provider_failover_started trace=%s primary_provider=%s primary_model=%s error_type=%s alternate_count=%d",
                REQUEST_TRACE_ID.get(), provider, model, type(first_error).__name__, len(alternates),
            )
            for attempt, (alt_provider, alt_model) in enumerate(alternates, start=1):
                try:
                    res = await chat_completion(alt_provider, messages, alt_model, user_id=user_id, max_tokens=max_tokens)
                    PERF_LOG.info(
                        "provider_failover_succeeded trace=%s attempt=%d provider=%s model=%s",
                        REQUEST_TRACE_ID.get(), attempt, alt_provider, alt_model,
                    )
                    return (*res, alt_provider)
                except Exception as alt_error:
                    PERF_LOG.warning(
                        "provider_failover_attempt_failed trace=%s attempt=%d provider=%s model=%s error_type=%s",
                        REQUEST_TRACE_ID.get(), attempt, alt_provider, alt_model, type(alt_error).__name__,
                    )
                    continue
        PERF_LOG.error(
            "provider_failover_exhausted trace=%s provider=%s model=%s error_type=%s",
            REQUEST_TRACE_ID.get(), provider, model, type(first_error).__name__,
        )
        raise first_error


def vip_daily_tenths(user_id: int) -> int:
    with db() as c:
        r = c.execute("SELECT tenths FROM vip_daily_usage WHERE user_id=? AND day=?", (user_id, tehran_day())).fetchone()
    return int(r[0]) if r else 0

def vip_daily_add(user_id: int, tenths: int):
    if tenths <= 0:
        return
    with db() as c:
        c.execute(
            "INSERT INTO vip_daily_usage(user_id,day,tenths) VALUES(?,?,?) "
            "ON CONFLICT(user_id,day) DO UPDATE SET tenths=tenths+excluded.tenths",
            (user_id, tehran_day(), int(tenths)),
        )

def vip_daily_allowed(user_id: int, needed_tenths: int) -> tuple[bool, int]:
    if user_id == ADMIN_ID or VIP_DAILY_LIMIT_TOKENS <= 0:
        return True, VIP_DAILY_LIMIT_TOKENS * 10
    limit_t = VIP_DAILY_LIMIT_TOKENS * 10
    used_t = vip_daily_tenths(user_id)
    return (used_t + int(needed_tenths) <= limit_t), max(0, limit_t - used_t)

def redeem_promo_code(user_id: int, raw_code: str, lang: str = "fa") -> tuple[bool, str]:
    """Legacy wallet promo redemption is disabled; promo history remains intact."""
    return False, b(lang, "کدهای شارژ کیف پول غیرفعال‌اند؛ سهمیه مصرف از اشتراک تأمین می‌شود.",
                     "Wallet promo codes are disabled; usage is included in subscription quotas.")

def attach_referral(referred_user_id: int, referrer_user_id: int):
    if not referrer_user_id or referrer_user_id == referred_user_id:
        return
    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO referrals(referred_user_id,referrer_user_id,rewarded,created_at) VALUES(?,?,0,?)",
            (referred_user_id, referrer_user_id, datetime.now(timezone.utc).isoformat()),
        )

def grant_referral_on_first_approval(referred_user_id: int):
    """Referral records are retained, but no wallet credit is issued."""
    return None

def wallet_history_lines(user_id, limit=5, lang="fa"):
    is_en = (lang == "en")
    items = []
    with db() as c:
        for r in c.execute("SELECT created_at, delta_tenths FROM wallet_transactions WHERE user_id=? AND kind IN ('purchase','gift') ORDER BY id DESC LIMIT ?", (user_id, limit)):
            items.append((r["created_at"], r["delta_tenths"], "Wallet Top-up" if is_en else "شارژ کیف پول"))
        for r in c.execute("SELECT ts, model, kind, detail FROM usage WHERE user_id=? AND provider='kaya' AND status='ok' ORDER BY id DESC LIMIT ?", (user_id, limit * 3)):
            m = re.search(r"wallet_tenths=(\d+)", r["detail"] or "")
            if m:
                prefix = ("Chat " if r["kind"] == "text" else "Image ") if is_en else ("پیام با " if r["kind"] == "text" else "تصویر با ")
                label = prefix + short_model_name(r["model"])
                items.append((r["ts"], -int(m.group(1)), label))
    items.sort(key=lambda x: x[0], reverse=True)
    unit = "tokens" if is_en else "توکن"
    return [f"• {delta / 10:+.1f} {unit} — {html_escape(desc)}" for _, delta, desc in items[:limit]]

class DiscreetBot(ExtBot):
    """Hides upstream provider names from customer messages while preserving model names and English UI."""
    @staticmethod
    def _clean(chat_id, text):
        if not isinstance(text, str):
            return text
        if text.startswith(ANSWER_MARK):
            return text[len(ANSWER_MARK):]
        if str(chat_id) == str(ADMIN_ID) and not HIDE_PROVIDER_NAMES_FOR_ADMIN:
            return text
        try:
            uid = int(chat_id)
            lang = get_user_lang(uid)
        except Exception:
            lang = "fa"
        return hide_providers(text, lang=lang)

    async def send_message(self, chat_id, text, *args, **kwargs):
        return await super().send_message(chat_id, self._clean(chat_id, text), *args, **kwargs)

    async def edit_message_text(self, text, chat_id=None, *args, **kwargs):
        return await super().edit_message_text(self._clean(chat_id, text), chat_id, *args, **kwargs)

    async def send_photo(self, chat_id, photo, caption=None, *args, **kwargs):
        return await super().send_photo(chat_id, photo, self._clean(chat_id, caption), *args, **kwargs)

    async def answer_callback_query(self, callback_query_id, text=None, *args, **kwargs):
        try:
            return await super().answer_callback_query(callback_query_id, text, *args, **kwargs)
        except BadRequest as exc:
            # Telegram invalidates callback query IDs shortly after delivery.
            # A delayed tap must not crash the handler or flood the log.
            message = str(exc).lower()
            expired_markers = (
                "query is too old",
                "response timeout expired",
                "query id is invalid",
            )
            if any(marker in message for marker in expired_markers):
                logging.getLogger("drn").debug(
                    "ignored expired Telegram callback query: %s", message[:180]
                )
                return None
            raise

def subscription_file_max_bytes(plan: str) -> int:
    """Per-plan maximum document size for app and Telegram upload paths."""
    return SUBSCRIPTION_FILE_MAX_BYTES.get(
        normalize_subscription_plan(plan), SUBSCRIPTION_FILE_MAX_BYTES["free"]
    )

def _drn_extract_uploaded_document(filename: str, mime_type: str, raw: bytes, max_bytes: int = 10 * 1024 * 1024) -> str:
    """Extract text from common office/text uploads without changing provider APIs."""
    import io, zipfile, xml.etree.ElementTree as ET
    name = (filename or "").lower()
    mime = (mime_type or "").lower()
    if not raw or len(raw) > max_bytes:
        raise ValueError(f"حجم فایل از سقف مجاز این پلن ({max_bytes // (1024 * 1024)} مگابایت) بیشتر است.")
    text = ""
    if name.endswith((".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm", ".py", ".log", ".yaml", ".yml", ".ini")) or mime.startswith("text/"):
        for enc in ("utf-8-sig", "utf-16", "cp1256", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    elif name.endswith(".docx") or "wordprocessingml" in mime:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml_data = zf.read("word/document.xml")
        root = ET.fromstring(xml_data)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paras = []
        for para in root.findall(".//w:p", ns):
            line = "".join((node.text or "") for node in para.findall(".//w:t", ns))
            if line.strip(): paras.append(line)
        text = "\n".join(paras)
    elif name.endswith(".pdf") or mime == "application/pdf":
        try:
            from pypdf import PdfReader
        except Exception:
            try:
                from PyPDF2 import PdfReader
            except Exception as exc:
                raise ValueError("برای خواندن PDF، کتابخانه pypdf را نصب کن: pip install pypdf") from exc
        reader = PdfReader(io.BytesIO(raw))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    else:
        raise ValueError("این نوع فایل پشتیبانی نمی‌شود. فرمت‌های مجاز: PDF، DOCX، TXT، MD، CSV، JSON، XML، HTML، PY و فایل‌های متنی.")
    text = re.sub(r"\x00", "", text)
    text = text.strip()
    if not text:
        raise ValueError("از این فایل متن قابل استخراج پیدا نشد؛ اگر فایل اسکن‌شده است، آن را به‌صورت تصویر ارسال کن.")
    return text[:60000]

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.document:
        return
    uid = int(user.id)
    lang = get_user_lang(uid, context)
    if context.user_data.get("mode") != "text":
        await message.reply_text("برای تحلیل فایل، ابتدا وارد بخش گفت‌وگوی متنی شو." if lang != "en" else "Switch to Text Chat before uploading a document.")
        return
    if context.user_data.get("awaiting_admin_password"):
        await message.reply_text("ابتدا رمز مدیریت را با پیام متنی وارد کن." if lang != "en" else "Enter the admin password as a text message first.")
        return
    plan = current_subscription_plan(uid)
    max_file_bytes = subscription_file_max_bytes(plan)
    declared_size = int(getattr(message.document, "file_size", 0) or 0)
    if declared_size > max_file_bytes:
        limit_mb = max_file_bytes // (1024 * 1024)
        await message.reply_text(
            f"سقف حجم فایل در پلن {plan.upper()} برابر {limit_mb} مگابایت است. فایل کوچک‌تری ارسال کن."
            if lang != "en" else
            f"The {plan.upper()} plan allows files up to {limit_mb} MB. Please send a smaller file."
        )
        return
    try:
        tg_file = await context.bot.get_file(message.document.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        extracted = _drn_extract_uploaded_document(message.document.file_name or "", message.document.mime_type or "", raw, max_file_bytes)
        caption = (message.caption or "").strip()
        lead = caption + "\n\n" if caption else "لطفاً فایل پیوست را تحلیل کن و به پرسش‌های داخل توضیحات پاسخ بده.\n\n"
        context.user_data["_document_text"] = lead + "[متن استخراج‌شده از فایل: " + (message.document.file_name or "document") + "]\n" + extracted
        # Reuse the normal text pipeline: plan quota, model routing, wallet billing and history.
        await handle_text(update, context)
    except Exception as exc:
        await message.reply_text(("خواندن فایل ناموفق بود: " if lang != "en" else "Could not read the file: ") + str(exc)[:1500])
    finally:
        context.user_data.pop("_document_text", None)

async def _handle_text_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or (not update.message.text and not context.user_data.get("_document_text")):
        return
    if context.user_data.get("awaiting_admin_password"):
        context.user_data["awaiting_admin_password"] = False
        supplied = update.message.text.strip()

        try:
            await update.message.delete()
        except Exception:
            pass

        lang = get_user_lang(update.effective_user.id, context)
        if update.effective_user.id != ADMIN_ID:
            await update.effective_message.reply_text(t(lang, "admin_denied"))
            return

        if not ADMIN_PASSWORD:
            await update.effective_message.reply_text(t(lang, "admin_pw_missing"))
            return

        fails_map = context.application.bot_data.setdefault("admin_pw_fails", {})
        rec = fails_map.get(update.effective_user.id, {"count": 0, "until": 0.0})
        if time.time() < rec["until"]:
            wait_sec = int(rec["until"] - time.time()) + 1
            await update.effective_message.reply_text(t(lang, "admin_pw_locked_sec", sec=wait_sec))
            return
        if hmac.compare_digest(supplied, ADMIN_PASSWORD):
            fails_map.pop(update.effective_user.id, None)
            admin_session_start(update.effective_user.id)
            await show_admin_panel(update, context)
        else:
            rec["count"] += 1
            if rec["count"] >= 5:
                rec["until"] = time.time() + 300
                rec["count"] = 0
                fails_map[update.effective_user.id] = rec
                await update.effective_message.reply_text(t(lang, "admin_pw_locked"))
            else:
                fails_map[update.effective_user.id] = rec
                await update.effective_message.reply_text(t(lang, "admin_pw_wrong", count=rec["count"]))
        return
    mode = context.user_data.get("mode")
    if mode not in ("text", "image"):
        await update.message.reply_text(t(get_user_lang(update.effective_user.id, context), "choose_start"))
        return
    user_id = update.effective_user.id
    lang = get_user_lang(user_id, context)
    prompt = (update.message.text or "").strip()
    uploaded_document_text = context.user_data.pop("_document_text", "")
    if uploaded_document_text:
        prompt = (prompt + "\n\n" + uploaded_document_text).strip()
    if not prompt:
        return
    if mode == "text" and subscription_nsfw_locked(user_id, "text") and nsfw_text_detected(prompt):
        await update.message.reply_text(
            "قفل محتوای بزرگسالانه روشن است؛ این درخواست قابل پردازش نیست."
            if lang != "en" else "NSFW lock is enabled; this prompt cannot be processed."
        )
        return
    if mode == "image":
        image_provider = selected_image_provider(user_id)
        image_model = selected_image_model(user_id)
        nsfw_locked = subscription_nsfw_locked(user_id, "image")
        if nsfw_locked and nsfw_text_detected(prompt):
            await update.message.reply_text("قفل محتوای بزرگسالانه روشن است؛ این درخواست قابل پردازش نیست." if lang != "en" else "NSFW lock is enabled; this prompt cannot be processed.")
            return
        if image_provider == "kaya":
            img_unlocked, plan, _ = _paid_image_unlock_status(user_id)
            if not img_unlocked:
                await _reply_paid_locked(update.message, "Image Studio" if lang == "en" else "تولید تصویر", 0, 0, edit=False, banner_mode="image", lang=lang)
                return
            if not image_model:
                await update.message.reply_text(t(lang, "img_no_model"), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "img_pick_paid_btn"), callback_data="image:tier:paid")], [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")]]))
                return
            if not subscription_model_allowed(user_id, image_model, "image"):
                required = subscription_model_required_plan(image_model, "image")
                msg = subscription_required_message(image_model, "image", lang)
                await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(("ارتقای اشتراک به Pro" if required == "pro" else "ارتقای اشتراک به Plus") if lang != "en" else ("Upgrade to Pro" if required == "pro" else "Upgrade to Plus"), callback_data="subscriptions")]]))
                return
            quota_ok, _, _ = reserve_subscription_quota(user_id, "image")
            if not quota_ok:
                await update.message.reply_text(("سقف اعتبار مصرفی پلن شما در بازه ۶ساعته، ۲۴ساعته یا ۳۰روزه تکمیل شده است." if lang != "en" else "Your plan's rolling usage-credit limit has been reached."), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مشاهده اشتراک" if lang != "en" else "Subscription", callback_data="subscriptions")]]))
                return
            image_quota_reserved = True
            image_reserve = 0
            image_hold = None
            if not SUBSCRIPTION_USAGE_ONLY:
                try:
                    image_reserve = wallet_image_reserve_tenths(image_model)
                    image_hold = wallet_reserve(user_id, image_reserve, "image", f"Image preauthorization {image_model}")
                    if not image_hold:
                        bal = wallet_balance(user_id)
                        raise RuntimeError(f"موجودی کیف پول کافی نیست. رزرو لازم: {image_reserve/10:.1f} توکن Drn؛ موجودی: {int(bal['balance_tenths'])/10:.1f}. ابتدا کیف پول را شارژ کن.")
                except Exception as reserve_error:
                    release_subscription_quota(user_id, "image")
                    await update.message.reply_text(localize_error(str(reserve_error),lang))
                    return
            status_msg = await update.message.reply_text(t(lang, "img_wait_paid"))
            image_reservation_open = not SUBSCRIPTION_USAGE_ONLY
            image_pending = False
            image_delivered = False
            try:
                async with kaya_lock(image_model):
                    image_started_at = datetime.now(timezone.utc)
                    image_before_total = await kaya_account_total_used() if not SUBSCRIPTION_USAGE_ONLY else None
                    image_data, image_usage = await kaya_image_generate(prompt, image_model, allow_nsfw=(not nsfw_locked))
                    image_after_total = await kaya_account_total_used() if not SUBSCRIPTION_USAGE_ONLY else None
                    if nsfw_locked and kaya_output_flagged_nsfw(image_usage):
                        raise RuntimeError("خروجی توسط نشانگر ایمنی سرویس نامناسب تشخیص داده شد و ارسال نشد.")
                    final_cost = None
                    img_src = "subscription_included"
                    img_note = "usage included in the active subscription quota"
                    img_cost_credits = img_cost_toman = img_request_id = None
                    if not SUBSCRIPTION_USAGE_ONLY:
                        final_cost, img_src, img_note, img_cost_credits, img_cost_toman, img_request_id = await resolve_kaya_image_charge(
                            user_id, image_model, image_usage, before_total=image_before_total,
                            after_total=image_after_total, started_at=image_started_at)
                if not SUBSCRIPTION_USAGE_ONLY and final_cost is None:
                    rec_id = create_billing_reconciliation(user_id,"image",image_model,image_started_at,image_usage,image_hold,image_reserve,
                        "actual image cost unavailable; no estimated charge; output withheld",response_id=img_request_id,
                        before_total=image_before_total,after_total=image_after_total)
                    wallet_refund(user_id,image_reserve,"image","بازگشت رزرو؛ هزینه واقعی تصویر هنوز قابل تأیید نیست",refund_key=f"img_unknown:{image_hold}",hold_id=image_hold)
                    image_reservation_open = False
                    image_pending = True
                    raise RuntimeError(f"هزینه واقعی این تصویر هنوز از KayaAI قابل تأیید نیست؛ تصویر ارسال نشد و مبلغ رزروشده برگشت خورد. مورد تطبیق مالی #{rec_id} ثبت شد.")
                if not SUBSCRIPTION_USAGE_ONLY and not wallet_can_settle(user_id,image_reserve,final_cost):
                    rec_id = create_billing_reconciliation(user_id,"image",image_model,image_started_at,image_usage,image_hold,image_reserve,
                        "actual image charge exceeds reserved amount and wallet balance; output withheld",response_id=img_request_id,
                        before_total=image_before_total,after_total=image_after_total,final_tenths=final_cost,actual_cost_toman=img_cost_toman)
                    wallet_refund(user_id,image_reserve,"image","بازگشت رزرو؛ موجودی برای هزینه واقعی کافی نبود",refund_key=f"img_short:{image_hold}",hold_id=image_hold)
                    image_reservation_open = False
                    image_pending = True
                    raise RuntimeError(f"هزینه واقعی تصویر از سقف رزرو بیشتر است و موجودی کافی نیست؛ تصویر ارسال نشد و رزرو برگشت خورد. تطبیق مالی #{rec_id} ثبت شد.")
                if image_data.startswith(("http://", "https://")):
                    await update.message.reply_photo(photo=image_data, caption=(t(lang, "img_done_cap_short", model=short_model_name(image_model)) if lang == "en" else f"تصویر ✅ تولید شد\nمدل: {short_model_name(image_model)}"))
                elif image_data.startswith("data:"):
                    import base64
                    from io import BytesIO
                    raw = base64.b64decode(image_data.split(",", 1)[1])
                    await update.message.reply_photo(photo=BytesIO(raw), caption=b(lang, f"تصویر ✅ تولید شد\nمدل: {short_model_name(image_model)}", f"✅ Image created\nModel: {short_model_name(image_model)}"))
                else:
                    import base64
                    from io import BytesIO
                    raw = base64.b64decode(image_data)
                    await update.message.reply_photo(photo=BytesIO(raw), caption=b(lang, f"تصویر ✅ تولید شد\nمدل: {short_model_name(image_model)}", f"✅ Image created\nModel: {short_model_name(image_model)}"))
                image_delivered = True
                if not SUBSCRIPTION_USAGE_ONLY:
                    settled, shortfall = wallet_settle(user_id,image_reserve,final_cost,"image",
                        f"Image settlement {image_model}; src={img_src}; {img_note}",hold_id=image_hold)
                    if not settled:
                        rec_id = create_billing_reconciliation(user_id,"image",image_model,image_started_at,image_usage,image_hold,image_reserve,
                            f"image delivered; settlement deferred; shortfall={shortfall}",response_id=img_request_id,
                            before_total=image_before_total,after_total=image_after_total,final_tenths=final_cost,
                            actual_cost_toman=img_cost_toman,delivered=True)
                        image_pending = True
                        raise RuntimeError(f"تصویر ارسال شد اما تسویه مالی نیازمند بررسی است؛ شناسه پیگیری #{rec_id}.")
                    image_reservation_open = False
                    record_paid_ledger(user_id,"image",image_model,img_src,final_cost,img_note,actual_provider_cost_toman=img_cost_toman)
                record_usage(user_id, "kaya", image_model, "image", image_usage if isinstance(image_usage, dict) else {}, "ok",
                             detail=f"actual_cost_source={img_src}; {img_note}",
                             actual_cost_credits=img_cost_credits, actual_cost_toman=img_cost_toman,
                             cost_source=img_src, provider_request_id=img_request_id)
                await status_msg.delete()
            except Exception as e:
                if image_reservation_open and not (image_delivered and image_pending):
                    wallet_refund(user_id,image_reserve,"image","بازپرداخت تولید تصویر ناموفق",refund_key=f"img_err:{image_hold}",hold_id=image_hold)
                    image_reservation_open = False
                if image_quota_reserved and not image_delivered:
                    release_subscription_quota(user_id, "image")
                record_usage(user_id, "kaya", image_model, "image", status="error", detail=str(e))
                if image_delivered and not image_reservation_open:
                    logging.getLogger("drn").exception("post-delivery step failed")
                    return
                await status_msg.edit_text(t(lang, "img_err_refund", err=localize_error(e, lang)[:1400]))
            return
        image_plan = current_subscription_plan(user_id)
        image_quota_reserved = False
        quota_ok, _, _ = reserve_subscription_quota(user_id, "image")
        if not quota_ok:
            await update.message.reply_text(("سقف اعتبار مصرفی پلن شما در بازه ۶ساعته، ۲۴ساعته یا ۳۰روزه تکمیل شده است." if lang != "en" else "Your plan's rolling usage-credit limit has been reached."), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مشاهده اشتراک" if lang != "en" else "Subscription", callback_data="subscriptions")]]))
            return
        image_quota_reserved = True
        left = free_cooldown_left(context, user_id, "image") if image_plan == "free" else 0
        if left:
            await update.message.reply_text(t(lang, "img_free_cooldown", cd=FREE_IMAGE_COOLDOWN, left=left) if lang == "en" else f"⏱ تولید تصویر رایگان هر {FREE_IMAGE_COOLDOWN} ثانیه یک بار ممکن است؛ {left} ثانیه دیگر دوباره تلاش کن.")
            return
        context.user_data["_free_kind"] = "image"
        status_msg = await update.message.reply_text(t(lang, "img_wait_free"))
        try:
            image_url, job_id = await image_generate(
                prompt, image_model, user_id=user_id,
                chat_id=update.effective_chat.id,
                allow_nsfw=(not nsfw_locked)
            )
            if image_url.startswith("http://") or image_url.startswith("https://"):
                await update.message.reply_photo(photo=image_url, caption=(t(lang, "img_free_job_cap", job_id=job_id) if lang == "en" else f"تولید شد | Job: {job_id}"))
            elif image_url.startswith("data:"):
                import base64
                from io import BytesIO
                raw = base64.b64decode(image_url.split(",", 1)[1])
                await update.message.reply_photo(photo=BytesIO(raw), caption=b(lang, f"تولید شد | Job: {job_id}", f"Done | Job: {job_id}"))
            else:
                await update.message.reply_text(t(lang, "img_free_no_url") if lang == "en" else "خروجی تصویر دریافت شد اما قالب URL ناشناخته است.")
            record_usage(user_id, "horde", "auto-top-7", "image", status="ok", detail=f"job={job_id}")
            if image_plan == "free":
                free_usage_add(user_id, "image")
            finish_horde_job(job_id, "ok", f"job={job_id}")
            await status_msg.delete()
        except HordePendingError as e:
            save_horde_job(e.job_id, user_id, update.effective_chat.id, image_model, prompt)
            record_usage(user_id, "horde", "auto-top-7", "image", status="pending", detail=f"job={e.job_id}")
            if image_plan == "free":
                free_usage_add(user_id, "image")
            await status_msg.edit_text(t(lang, "img_free_pending", job_id=e.job_id) if lang == "en" else "⏳ تصویر هنوز در صف یا پردازش است.\nدرخواست را دوباره نفرست؛ برای پیگیری /jobs را بزن.\nشناسه: " + e.job_id)
        except HordeFailedError as e:
            if image_quota_reserved:
                release_subscription_quota(user_id, "image")
            record_usage(user_id, "horde", "auto-top-7", "image", status="error", detail=f"job={e.job_id}; {str(e)}")
            await status_msg.edit_text(t(lang, "img_free_failed", err=localize_error(e, lang)[:1200], job_id=e.job_id) if lang == "en" else "تولید ⚠️ تصویر کامل نشد.\n" + str(e)[:1200] + f"\nشناسه: {e.job_id}")
        except Exception as e:
            if image_quota_reserved:
                release_subscription_quota(user_id, "image")
            record_usage(user_id, "horde", "auto-top-7", "image", status="error", detail=str(e))
            await status_msg.edit_text(t(lang, "img_free_err", err=localize_error(e, lang)[:1200]) if lang == "en" else "مشکل ⚠️ در ارسال یا دریافت تصویر:\n" + str(e)[:1200])
        return

    provider = selected_provider(user_id)
    paid_text_reserved = False
    text_hold = None
    reserve_tenths = 0
    text_pending = False
    bill_src, bill_note, actual_tenths = "", "", None
    quota_reserved = False
    active_plan = current_subscription_plan(user_id)
    paid_max_tokens = {"go": 2048, "plus": 2048, "pro": 4096}.get(active_plan) if provider == "kaya" else None
    has_subscription = active_plan in ("go", "plus", "pro")
    is_paid_subscription = provider == "kaya" and has_subscription
    if provider == "kaya":
        if not has_subscription:
            await _reply_paid_locked(update.message, "Text Chat" if lang == "en" else "گفت‌وگوی متنی", 0, 0, edit=False, lang=lang)
            return
        context.user_data["text_tier"] = "paid"
        active_model_for_gate = selected_model(user_id, provider)
        if not subscription_model_allowed(user_id, active_model_for_gate, "text"):
            await update.message.reply_text(
                "این مدل در پلن فعلی قفل است؛ برای مدل‌های پیشرفته اشتراک Pro لازم است."
                if lang != "en" else "This model is locked on your current plan; Pro is required.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("اشتراک VIP" if lang != "en" else "Subscription", callback_data="subscriptions")]]))
            return
    if has_subscription:
        quota_ok, _, _ = reserve_subscription_quota(user_id, "text")
        if not quota_ok:
            await update.message.reply_text(
                "سقف اعتبار مصرفی پلن شما در بازه ۶ساعته، ۲۴ساعته یا ۳۰روزه تکمیل شده است." if lang != "en" else "Your plan's rolling usage-credit limit has been reached.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مشاهده اشتراک" if lang != "en" else "Subscription", callback_data="subscriptions")]]))
            return
        quota_reserved = True
    else:
        left = free_cooldown_left(context, user_id, "text")
        if left:
            await update.message.reply_text(t(lang, "txt_free_cooldown", left=left) if lang == "en" else f"⏱ برای جلوگیری از فشار روی سرویس رایگان، {left} ثانیه دیگر پیام بعدی را بفرست.")
            return
        quota_ok, _, _ = reserve_subscription_quota(user_id, "text")
        if not quota_ok:
            await update.message.reply_text(
                "سقف اعتبار مصرفی پلن رایگان در بازه ۶ساعته، ۲۴ساعته یا ۳۰روزه تکمیل شده است."
                if lang != "en" else "The Free plan rolling usage-credit limit has been reached.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("مشاهده اشتراک" if lang != "en" else "Subscription", callback_data="subscriptions")]]))
            return
        quota_reserved = True
        context.user_data["_free_kind"] = "text"
    history_key = provider
    history = get_history(context, user_id, history_key)
    history.append({"role": "user", "content": prompt})
    trim_history(history)
    context.user_data["_user_id"] = user_id
    active_plan_for_features = current_subscription_plan(user_id)
    paid_features_allowed = active_plan_for_features in ("go", "plus", "pro")
    thinking_active = mode == "text" and paid_features_allowed and _drn_paid_feature_state_from_user(user_id, "thinking")
    normal_search_active = mode == "text" and should_use_paid_web_search(prompt, context.user_data)
    ws_active_txt = t(lang, "ws_active") if normal_search_active else ""
    status_msg = await update.message.reply_text(t(lang, "preparing_reply", model=short_model_name(selected_model(user_id, provider)), ws=ws_active_txt))
    cancel_event = STREAM_CANCEL_EVENT.get()
    if cancel_event is not None and cancel_event.is_set():
        if quota_reserved:
            release_subscription_quota(user_id, "text")
            quota_reserved = False
        if history and history[-1].get("role") == "user":
            history.pop()
        try:
            await status_msg.delete()
        except Exception:
            pass
        return
    active_model = selected_model(user_id, provider)
    web_hits = []
    messages_to_send = with_system_prompt(history, lang=lang)
    if thinking_active and messages_to_send:
        thinking_instruction = (
            "Use a deliberate, careful problem-solving process. Verify assumptions, check calculations and edge cases, compare plausible interpretations, and provide a concise answer with conclusions and relevant reasoning. Do not reveal private chain-of-thought; provide only a brief rationale."
            if lang == "en" else
            "با دقت و مرحله‌به‌مرحله مسئله را حل کن؛ فرض‌ها، محاسبات و حالت‌های مرزی را بررسی کن و تفسیرهای محتمل را مقایسه کن. پاسخ نهایی را دقیق و منظم همراه با جمع‌بندی و دلیل کوتاه ارائه بده. زنجیره فکر خصوصی را افشا نکن و فقط خلاصه استدلال قابل‌ارائه را بیان کن."
        )
        messages_to_send.insert(0, {"role": "system", "content": thinking_instruction})
    if normal_search_active:
        web_hits = await perform_paid_web_search(prompt)
        if web_hits:
            messages_to_send = [messages_to_send[0], build_web_search_context_message(prompt, web_hits)] + messages_to_send[1:]
    paid_lock = kaya_lock(active_model)
    paid_lock_held = False
    if is_paid_subscription:
        lock_wait_started = time.perf_counter()
        if cancel_event is None:
            await paid_lock.acquire()
        else:
            lock_task = asyncio.create_task(paid_lock.acquire())
            cancel_task = asyncio.create_task(cancel_event.wait())
            done, _pending = await asyncio.wait(
                {lock_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task in done and cancel_event.is_set():
                if lock_task.done() and not lock_task.cancelled() and lock_task.result():
                    paid_lock.release()
                else:
                    lock_task.cancel()
                    await asyncio.gather(lock_task, return_exceptions=True)
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
                if quota_reserved:
                    release_subscription_quota(user_id, "text")
                    quota_reserved = False
                if history and history[-1].get("role") == "user":
                    history.pop()
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                return
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)
            await lock_task
        paid_lock_held = True
        PERF_LOG.info(
            "kaya_model_lock_acquired trace=%s model=%s wait_ms=%d",
            REQUEST_TRACE_ID.get(), active_model,
            int((time.perf_counter() - lock_wait_started) * 1000),
        )
    req_started = datetime.now(timezone.utc)
    pending_settle = None
    delivered = False
    try:
        if cancel_event is not None and cancel_event.is_set():
            if paid_lock_held:
                paid_lock.release()
                paid_lock_held = False
            if quota_reserved:
                release_subscription_quota(user_id, "text")
                quota_reserved = False
            if history and history[-1].get("role") == "user":
                history.pop()
            try:
                await status_msg.delete()
            except Exception:
                pass
            return
        if is_paid_subscription and not SUBSCRIPTION_USAGE_ONLY:
            reserve_candidates = [active_model] + [
                mid for mid, _label in get_kaya_fixed_models(lang, user_id=user_id)
                if subscription_model_allowed(user_id, mid, "text") and kaya_model_rates(mid) is not None
            ]
            reserve_values = [wallet_text_reserve_tenths(mid, messages_to_send, paid_max_tokens or 2048)
                              for mid in dict.fromkeys(reserve_candidates)]
            reserve_tenths = max(reserve_values)
            text_hold = wallet_reserve(
                user_id, reserve_tenths, "text", f"Text preauthorization {active_model} with plan-safe failover",
                retain_on_recovery=STREAM_DELTA_CALLBACK.get() is not None,
                model=active_model, started_at=req_started,
            )
            if not text_hold:
                bal = wallet_balance(user_id)
                raise RuntimeError(f"موجودی کیف پول کافی نیست. رزرو لازم: {reserve_tenths/10:.1f} توکن Drn؛ موجودی: {int(bal['balance_tenths'])/10:.1f}. ابتدا کیف پول را شارژ کن.")
            paid_text_reserved = True
        answer, usage, model, response_headers, provider = await chat_with_failover(provider, messages_to_send, active_model, user_id, paid_max_tokens, True)
        if subscription_nsfw_locked(user_id, "text") and (
            nsfw_text_detected(answer or "") or kaya_output_flagged_nsfw(usage)
        ):
            raise RuntimeError("خروجی توسط فیلتر محتوای بزرگسالانه مسدود شد و ارسال نشد.")
        if answer:
            history.append({"role": "assistant", "content": answer})
            trim_history(history)
        cancelled_without_output = bool(cancel_event is not None and cancel_event.is_set() and not answer and not usage.get("_streamed"))
        if cancelled_without_output and history and history[-1].get("role") == "user":
            history.pop()
        if cancelled_without_output and quota_reserved:
            release_subscription_quota(user_id, "text")
            quota_reserved = False
        if is_paid_subscription and not SUBSCRIPTION_USAGE_ONLY:
            if cancelled_without_output:
                actual_tenths, bill_src, bill_note = None, "cancelled_no_output", "cancelled before any assistant output; provider charge not passed to user"
            else:
                billing_started = time.perf_counter()
                actual_tenths, bill_src, bill_note = await resolve_kaya_charge(user_id, model, usage, req_started, usage.get("_response_id"))
                PERF_LOG.info(
                    "kaya_billing_resolution trace=%s model=%s elapsed_ms=%d verified=%s source=%s",
                    REQUEST_TRACE_ID.get(), model,
                    int((time.perf_counter() - billing_started) * 1000),
                    actual_tenths is not None, bill_src,
                )
            if paid_lock_held:
                paid_lock.release(); paid_lock_held = False
            if cancelled_without_output:
                rec_id = create_billing_reconciliation(
                    user_id, "text", model, req_started, usage, text_hold, reserve_tenths,
                    "user cancelled before any assistant output; reservation refunded",
                    response_id=usage.get("_response_id"), delivered=False,
                )
                wallet_refund(
                    user_id, reserve_tenths, "text", "بازگشت رزرو؛ پاسخ پیش از اولین خروجی لغو شد",
                    refund_key=f"txt_cancel_no_output:{text_hold}", hold_id=text_hold,
                )
                paid_text_reserved = False
                bill_src = "cancelled_no_output"
                bill_note = f"billing_reconciliation={rec_id}; no assistant output delivered"
            elif actual_tenths is None:
                rec_id = create_billing_reconciliation(user_id,"text",model,req_started,usage,text_hold,reserve_tenths,
                    "streamed response; actual provider cost unavailable; reservation retained for reconciliation" if usage.get("_streamed") else
                    "actual text cost unavailable; no estimated charge; output withheld",response_id=usage.get("_response_id"),
                    delivered=bool(usage.get("_streamed")))
                text_pending = True
                if usage.get("_streamed"):
                    # Output is already visible. Keep the reservation attached to the pending
                    # reconciliation; never guess a partial charge or release it prematurely.
                    paid_text_reserved = False
                    bill_src = "pending_reconciliation"
                    bill_note = f"billing_reconciliation={rec_id}; reservation_retained"
                else:
                    wallet_refund(user_id,reserve_tenths,"text","بازگشت رزرو؛ هزینه واقعی متن قابل تأیید نبود",refund_key=f"txt_unknown:{text_hold}",hold_id=text_hold)
                    paid_text_reserved = False
                    raise RuntimeError(f"هزینه واقعی این درخواست از KayaAI قابل تأیید نیست؛ پاسخ ارسال نشد و رزرو برگشت خورد. مورد تطبیق مالی #{rec_id} ثبت شد.")
            if not cancelled_without_output and actual_tenths is not None and not wallet_can_settle(user_id,reserve_tenths,actual_tenths):
                rec_id = create_billing_reconciliation(user_id,"text",model,req_started,usage,text_hold,reserve_tenths,
                    "streamed response; actual charge exceeds reservation and available balance; reservation retained" if usage.get("_streamed") else
                    "actual text charge exceeds reserved amount and wallet balance; output withheld",response_id=usage.get("_response_id"),
                    final_tenths=actual_tenths,delivered=bool(usage.get("_streamed")))
                text_pending = True
                if usage.get("_streamed"):
                    paid_text_reserved = False
                    bill_src = "pending_reconciliation"
                    bill_note = f"billing_reconciliation={rec_id}; shortfall_requires_reconciliation"
                else:
                    wallet_refund(user_id,reserve_tenths,"text","بازگشت رزرو؛ موجودی برای هزینه واقعی کافی نبود",refund_key=f"txt_short:{text_hold}",hold_id=text_hold)
                    paid_text_reserved = False
                    raise RuntimeError(f"هزینه واقعی از موجودی قابل‌پرداخت بیشتر است؛ پاسخ ارسال نشد و رزرو برگشت خورد. تطبیق مالی #{rec_id} ثبت شد.")
        record_usage(user_id, provider, model, "text", usage, "ok", detail=("subscription_included_usage" if is_paid_subscription and SUBSCRIPTION_USAGE_ONLY else (f"actual_cost_source={bill_src}; {bill_note}" if is_paid_subscription else "")))
        # Do not call the billing endpoint after every chat turn. It is checked
        # only from the status screen so a billing 401 cannot delay working chat.
        extra = ""
        if provider == "apillmfree":
            rr = response_headers.get("X-RateLimit-Remaining-Requests")
            tt = response_headers.get("X-RateLimit-Remaining-Tokens")
            if rr is not None or tt is not None:
                save_quota_snapshot("apillmfree", rr, tt)
                extra = b(lang, f"\n\nسهمیه باقی‌مانده: درخواست={rr or 'نامشخص'} | توکن={tt or 'نامشخص'}", f"\n\nQuota left: requests={rr or '?'} | tokens={tt or '?'}")
        tail = extra
        if usage.get("_finish_reason") == "length":
            tail += t(lang, "txt_trunc_notice")

        sources_html = ""
        if web_hits:
            src_lines = [b(lang, "\n\n🌐 <b>منابع جست‌وجوی وب:</b>", "\n\n🌐 <b>Web sources:</b>")]
            for h in web_hits[:3]:
                src_lines.append(f"• <a href=\"{html_escape(h['url'])}\">{html_escape(h['title'][:80])}</a>")
            sources_html = "\n".join(src_lines)
        if answer:
            await send_long_reply(update.message, answer, tail, lang=lang, tail_html=sources_html)
            delivered = True
        else:
            delivered = bool(usage.get("_streamed"))
            if quota_reserved and not delivered:
                release_subscription_quota(user_id, "text")
                quota_reserved = False
            try:
                await status_msg.delete()
            except Exception:
                pass
        if is_paid_subscription and paid_text_reserved:
            m_cost = re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)",str(bill_note))
            actual_cost_toman = float(m_cost.group(1)) if m_cost else None
            settled, shortfall = wallet_settle(user_id,reserve_tenths,actual_tenths,"text",
                f"Text settlement {model}; src={bill_src}; {bill_note}",hold_id=text_hold)
            if not settled:
                rec_id = create_billing_reconciliation(user_id,"text",model,req_started,usage,text_hold,reserve_tenths,
                    f"text delivered; settlement deferred; shortfall={shortfall}",response_id=usage.get("_response_id"),
                    final_tenths=actual_tenths,actual_cost_toman=actual_cost_toman,delivered=True)
                text_pending = True
                raise RuntimeError(f"پاسخ ارسال شد اما تسویه کیف پول نیازمند بررسی است؛ شناسه پیگیری #{rec_id}.")
            paid_text_reserved = False
            record_paid_ledger(user_id,"text",model,bill_src,actual_tenths,bill_note,actual_provider_cost_toman=actual_cost_toman)
        if answer:
            save_history(user_id, history_key, prompt, answer)
        try:
            await status_msg.delete()
        except Exception:
            pass
        if answer and context.user_data.get("_free_kind") == "text":
            free_usage_add(user_id, "text")
    except Exception as e:
        cancel_event = STREAM_CANCEL_EVENT.get()
        if is_paid_subscription and paid_text_reserved and (
            (cancel_event is not None and cancel_event.is_set()) or STREAM_DELTA_CALLBACK.get() is not None
        ):
            stream_usage = locals().get("usage", {}) or {}
            try:
                partial_tenths, partial_source, partial_note = await resolve_kaya_charge(
                    user_id, active_model, stream_usage, req_started, stream_usage.get("_response_id")
                )
            except Exception:
                partial_tenths, partial_source, partial_note = None, "none", "partial_cancel_usage_lookup_failed"
            if partial_tenths is not None and wallet_can_settle(user_id, reserve_tenths, partial_tenths):
                settled, _shortfall = wallet_settle(
                    user_id, reserve_tenths, partial_tenths, "text",
                    f"Cancelled text settlement {active_model}; src={partial_source}; {partial_note}",
                    hold_id=text_hold,
                )
                if settled:
                    cost_match = re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)", str(partial_note))
                    record_paid_ledger(
                        user_id, "text", active_model, partial_source, partial_tenths, partial_note,
                        actual_provider_cost_toman=float(cost_match.group(1)) if cost_match else None,
                    )
                    paid_text_reserved = False
            if partial_tenths is None or paid_text_reserved:
                partial_cost_match = re.search(
                    r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)", str(partial_note)
                )
                rec_id = create_billing_reconciliation(
                    user_id, "text", active_model, req_started, stream_usage, text_hold,
                    reserve_tenths, "stream request interrupted; actual provider usage pending",
                    response_id=stream_usage.get("_response_id"), final_tenths=partial_tenths,
                    actual_cost_toman=float(partial_cost_match.group(1)) if partial_cost_match else None,
                )
                text_pending = True
                paid_text_reserved = False
                PERF_LOG.warning("cancelled_request_billing_pending trace=%s reconciliation=%s",
                                 REQUEST_TRACE_ID.get(), rec_id)
        streamed_visible = bool(stream_usage.get("_streamed")) if isinstance(stream_usage, dict) else False
        if quota_reserved and not delivered and not streamed_visible:
            release_subscription_quota(user_id, "text")
            quota_reserved = False
        if paid_text_reserved and not (delivered and text_pending):
            wallet_refund(user_id, reserve_tenths, "text", "بازپرداخت پیام متنی ناموفق KayaAI", refund_key=f"txt_err:{text_hold}", hold_id=text_hold)
            paid_text_reserved = False
        # Remove the failed user turn so it does not poison future context.
        if not delivered and history and history[-1].get("role") == "assistant":
            history.pop()
        if history and history[-1].get("role") == "user":
            history.pop()
        record_usage(user_id, provider, active_model, "text", status="error", detail=str(e))
        msg = str(e)
        if "402" in msg or "payment_required" in msg.lower() or "insufficient" in msg.lower():
            msg += b(lang, "\n\n⚠️ اعتبار یا بودجه این سرویس کافی نیست؛ موجودی/بودجه حساب را بررسی کن.", "\n\n⚠️ This service is out of credit or budget.")
        elif "429" in msg:
            msg += b(lang, "\n\n⚠️ محدودیت نرخ یا سهمیه موقتاً پر شده است.", "\n\n⚠️ Rate limit or quota temporarily reached.")
        elif "401" in msg or "403" in msg:
            msg += b(lang, "\n\n⚠️ اگر از مدل پولی استفاده می‌کنی، موجودی کیف پول و وضعیت سرویس را بررسی کن.", "\n\n⚠️ If you use a paid model, check your wallet and the service status.")
        if delivered:
            logging.getLogger("drn").exception("post-delivery step failed")
        else:
            err_text = t(lang, "err_prefix", msg=localize_error(msg, lang)[:3000])
            try:
                await status_msg.edit_text(err_text)
            except Exception:
                await update.message.reply_text(err_text)
    finally:
        if paid_lock_held:
            paid_lock.release()

async def _handle_photo_analysis_impl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    uid = int(user.id)
    lang = get_user_lang(uid, context)
    if context.user_data.get("mode") != "text":
        await message.reply_text(
            "برای تحلیل تصویر، ابتدا وارد بخش «گفت‌وگوی متنی» شو و سپس عکس را ارسال کن."
            if lang != "en" else
            "To analyze an image, switch to Text Chat first, then send the image."
        )
        return

    provider = selected_provider(uid)
    if provider == "horde":
        await message.reply_text(
            "مدل انتخاب‌شده از تحلیل تصویر ورودی پشتیبانی نمی‌کند. از بخش مدل‌های متنی، یک مدل دارای قابلیت بینایی انتخاب کن."
            if lang != "en" else
            "The selected model provider does not support image input. Select a vision-capable text model."
        )
        return

    plan = current_subscription_plan(uid)
    model = selected_model(uid, provider)
    is_paid_subscription = provider == "kaya" and plan in ("go", "plus", "pro")
    if provider == "kaya":
        if not is_paid_subscription:
            await _reply_paid_locked(message, "Text Chat" if lang == "en" else "گفت‌وگوی متنی", 0, 0, edit=False, lang=lang)
            return
        if not subscription_model_allowed(uid, model, "text"):
            await message.reply_text(subscription_required_message(model, "text", lang))
            return

    prompt = (message.caption or "").strip()
    if not prompt:
        prompt = "این تصویر را با جزئیات مناسب تحلیل کن و نکات مهم آن را توضیح بده." if lang != "en" else "Analyze this image and explain its important details."
    if subscription_nsfw_locked(uid, "text") and nsfw_text_detected(prompt):
        await message.reply_text(
            "قفل محتوای بزرگسالانه روشن است؛ این درخواست قابل پردازش نیست."
            if lang != "en" else "NSFW lock is enabled; this request cannot be processed."
        )
        return

    photo_obj = None
    mime = ""
    if message.photo:
        photo_obj = message.photo[-1]
        mime = "image/jpeg"
    elif message.document and str(message.document.mime_type or "").lower().startswith("image/"):
        photo_obj = message.document
        mime = str(message.document.mime_type).lower()
    if photo_obj is None:
        return
    file_size = int(getattr(photo_obj, "file_size", 0) or 0)
    if file_size > 10 * 1024 * 1024:
        await message.reply_text("حجم تصویر حداکثر باید ۱۰ مگابایت باشد." if lang != "en" else "Image size must be 10 MB or less.")
        return

    is_free = plan == "free"
    if is_free:
        left = free_cooldown_left(context, uid, "image_analysis")
        if left:
            await message.reply_text(
                f"⏱ برای ارسال پیام بعدی {left} ثانیه صبر کن." if lang != "en" else f"⏱ Please wait {left} seconds before the next request."
            )
            return

    quota_reserved = False
    quota_ok, _, _ = reserve_subscription_quota(uid, "image_analysis")
    if not quota_ok:
        await message.reply_text(
            "سقف اعتبار مصرفی پلن شما در بازه ۶ساعته، ۲۴ساعته یا ۳۰روزه تکمیل شده است."
            if lang != "en" else
            "Your plan's rolling usage-credit limit has been reached."
        )
        return
    quota_reserved = True

    wallet_hold = None
    wallet_reserved = 0
    paid_lock = None
    paid_lock_held = False
    pending_billing = False
    delivered = False
    status_msg = None
    req_started = datetime.now(timezone.utc)
    try:
        tg_file = await context.bot.get_file(photo_obj.file_id)
        raw = bytes(await tg_file.download_as_bytearray())
        if not raw or len(raw) > 10 * 1024 * 1024:
            raise RuntimeError("حجم تصویر نامعتبر است یا از ۱۰ مگابایت بیشتر است.")
        # Validate the actual file signature rather than trusting Telegram MIME metadata.
        if raw.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            raise RuntimeError("فرمت تصویر پشتیبانی نمی‌شود؛ لطفاً JPG، PNG یا WEBP بفرست.")

        import base64
        image_url = "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
        history = get_history(context, uid, provider)
        user_content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
        request_messages = with_system_prompt(history + [{"role": "user", "content": user_content}], lang=lang)
        output_cap = {"go": 2048, "plus": 2048, "pro": 4096}.get(plan, 2048)
        status_msg = await message.reply_text(
            (f"در حال تحلیل تصویر با مدل {short_model_name(model)}…" if lang != "en" else f"Analyzing image with {short_model_name(model)}…")
        )

        if is_paid_subscription:
            paid_lock = kaya_lock(model)
            await paid_lock.acquire()
            paid_lock_held = True
            if not SUBSCRIPTION_USAGE_ONLY:
                # Reserve only when legacy wallet billing is explicitly enabled.
                vision_candidates = [mid for mid, _label in get_kaya_fixed_models(get_user_lang(uid), user_id=uid)
                                     if subscription_model_allowed(uid, mid, "text") and kaya_model_rates(mid) is not None]
                vision_candidates = list(dict.fromkeys([model] + vision_candidates))
                reserve_costs = []
                for candidate in vision_candidates:
                    rates = kaya_model_rates(candidate)
                    if rates is None:
                        continue
                    candidate_cost = (8192 * float(rates[0]) + output_cap * float(rates[1])) / 1_000_000.0
                    if math.isfinite(candidate_cost) and candidate_cost > 0:
                        reserve_costs.append(candidate_cost)
                if not reserve_costs:
                    raise RuntimeError("تعرفه معتبر برای مدل‌های مجاز تحلیل تصویر همگام‌سازی نشده است؛ درخواست اجرا نشد.")
                wallet_reserved = toman_to_wallet_tenths(apply_profit(max(reserve_costs)))
                wallet_hold = wallet_reserve(uid, wallet_reserved, "text", f"Vision preauthorization {model}")
                if not wallet_hold:
                    bal = wallet_balance(uid)
                    raise RuntimeError(f"موجودی کیف پول کافی نیست. رزرو لازم: {wallet_reserved/10:.1f} توکن Drn؛ موجودی: {int(bal['balance_tenths'])/10:.1f}.")

        answer, usage, returned_model, response_headers, provider = await chat_with_failover(
            provider, request_messages, model, uid,
            output_cap if is_paid_subscription else None,
            True, vision=True,
        )
        if subscription_nsfw_locked(uid, "text") and (
            nsfw_text_detected(answer or "") or kaya_output_flagged_nsfw(usage)
        ):
            raise RuntimeError("خروجی توسط فیلتر محتوای بزرگسالانه مسدود شد و ارسال نشد.")

        bill_src = bill_note = ""
        actual_tenths = None
        if is_paid_subscription and not SUBSCRIPTION_USAGE_ONLY:
            actual_tenths, bill_src, bill_note = await resolve_kaya_charge(
                uid, returned_model, usage, req_started, usage.get("_response_id")
            )
            if actual_tenths is None:
                rec_id = create_billing_reconciliation(
                    uid, "text", returned_model, req_started, usage, wallet_hold,
                    wallet_reserved, "vision actual cost unavailable; output withheld",
                    response_id=usage.get("_response_id"),
                )
                wallet_refund(uid, wallet_reserved, "text", "بازگشت رزرو تحلیل تصویر؛ هزینه واقعی نامشخص", refund_key=f"vision_unknown:{wallet_hold}", hold_id=wallet_hold)
                wallet_hold = None
                pending_billing = True
                raise RuntimeError(f"هزینه واقعی تحلیل تصویر قابل تأیید نبود؛ مبلغ رزروشده برگشت خورد. شناسه پیگیری #{rec_id}.")
            if not wallet_can_settle(uid, wallet_reserved, actual_tenths):
                rec_id = create_billing_reconciliation(
                    uid, "text", returned_model, req_started, usage, wallet_hold,
                    wallet_reserved, "vision actual charge exceeds reservation and available balance; output withheld",
                    response_id=usage.get("_response_id"), final_tenths=actual_tenths,
                )
                wallet_refund(uid, wallet_reserved, "text", "بازگشت رزرو تحلیل تصویر؛ موجودی ناکافی", refund_key=f"vision_short:{wallet_hold}", hold_id=wallet_hold)
                wallet_hold = None
                pending_billing = True
                raise RuntimeError(f"هزینه واقعی تحلیل تصویر از موجودی قابل‌پرداخت بیشتر بود؛ رزرو برگشت خورد. شناسه پیگیری #{rec_id}.")

        await send_long_reply(message, answer, lang=lang)
        delivered = True
        if is_paid_subscription and not SUBSCRIPTION_USAGE_ONLY:
            actual_cost_match = re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)", str(bill_note))
            actual_cost_toman = float(actual_cost_match.group(1)) if actual_cost_match else None
            settled, shortfall = wallet_settle(
                uid, wallet_reserved, actual_tenths, "text",
                f"Vision settlement {returned_model}; src={bill_src}; {bill_note}", hold_id=wallet_hold,
            )
            if not settled:
                rec_id = create_billing_reconciliation(
                    uid, "text", returned_model, req_started, usage, wallet_hold,
                    wallet_reserved, f"vision delivered; settlement deferred; shortfall={shortfall}",
                    response_id=usage.get("_response_id"), final_tenths=actual_tenths,
                    actual_cost_toman=actual_cost_toman, delivered=True,
                )
                pending_billing = True
                wallet_hold = None
                raise RuntimeError(f"پاسخ ارسال شد اما تسویه مالی نیازمند بررسی است؛ شناسه پیگیری #{rec_id}.")
            wallet_hold = None
            record_paid_ledger(uid, "text", returned_model, bill_src, actual_tenths, bill_note, actual_provider_cost_toman=actual_cost_toman)

        record_usage(
            uid, provider, returned_model, "text", usage, "ok",
            detail=("image_analysis; subscription_included_usage" if is_paid_subscription and SUBSCRIPTION_USAGE_ONLY else ("image_analysis; " + (f"actual_cost_source={bill_src}; {bill_note}" if is_paid_subscription else "independent_image_analysis_quota"))),
        )
        history.append({"role": "user", "content": f"[تصویر ارسالی] {prompt}"})
        history.append({"role": "assistant", "content": answer})
        trim_history(history)
        save_history(uid, provider, prompt, answer)
        if is_free:
            free_usage_add(uid, "image_analysis")
            context.user_data["_free_kind"] = "image_analysis"
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as exc:
        if wallet_hold is not None and not pending_billing:
            wallet_refund(uid, wallet_reserved, "text", "بازپرداخت تحلیل تصویر ناموفق", refund_key=f"vision_err:{wallet_hold}", hold_id=wallet_hold)
            wallet_hold = None
        if quota_reserved and not delivered:
            release_subscription_quota(uid, "image_analysis")
            quota_reserved = False
        record_usage(uid, provider, model, "text", status="error", detail="image_analysis; " + str(exc))
        if status_msg is not None:
            try:
                await status_msg.edit_text(
                    ("تحلیل تصویر انجام نشد: " if lang != "en" else "Image analysis failed: ") + localize_error(str(exc), lang)[:1800]
                )
            except Exception:
                await message.reply_text(localize_error(str(exc), lang)[:1800])
        else:
            await message.reply_text(localize_error(str(exc), lang)[:1800])
    finally:
        if paid_lock_held and paid_lock is not None:
            paid_lock.release()


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    uid = int(update.effective_user.id)
    busy = context.application.bot_data.setdefault("busy_users", set())
    if uid in busy:
        await update.message.reply_text(t(get_user_lang(uid, context), "busy_msg"))
        return
    busy.add(uid)
    try:
        await _handle_photo_analysis_impl(update, context)
    finally:
        kind = context.user_data.pop("_free_kind", None)
        if kind:
            context.application.bot_data.setdefault("free_last_done", {})[(kind, uid)] = time.time()
        busy.discard(uid)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or (not update.message.text and not context.user_data.get("_document_text")) or not update.effective_user:
        return
    uid = update.effective_user.id
    busy = context.application.bot_data.setdefault("busy_users", set())
    if uid in busy:
        await update.message.reply_text(t(get_user_lang(uid, context), "busy_msg"))
        return
    busy.add(uid)
    try:
        await _handle_text_impl(update, context)
    finally:
        kind = context.user_data.pop("_free_kind", None)
        if kind:
            context.application.bot_data.setdefault("free_last_done", {})[(kind, uid)] = time.time()
        busy.discard(uid)


async def billing_pending_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else 0
    if uid != ADMIN_ID or not admin_session_active(uid):
        await update.effective_message.reply_text(t(get_user_lang(uid,context),"admin_denied")); return
    with db() as c:
        rows = c.execute("SELECT id,user_id,kind,model,delivered,detail,created_at FROM billing_reconciliations WHERE status='pending' ORDER BY id LIMIT 30").fetchall()
    if not rows:
        await update.effective_message.reply_text("هیچ مورد تطبیق مالیِ باز وجود ندارد."); return
    lines=["<b>موارد تطبیق مالی باز</b>"]
    for r in rows:
        lines.append(f"#{r['id']} | user={r['user_id']} | {r['kind']} | {html_escape(r['model'])} | delivered={r['delivered']}\n{html_escape((r['detail'] or '')[:180])}")
    lines.append("\nبرای بررسی دستی: /billing_reconcile ID")
    await update.effective_message.reply_text("\n\n".join(lines),parse_mode="HTML")

async def billing_reconcile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else 0
    if uid != ADMIN_ID or not admin_session_active(uid):
        await update.effective_message.reply_text(t(get_user_lang(uid,context),"admin_denied")); return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("فرمت: /billing_reconcile ID"); return
    rid=int(context.args[0])
    with db() as c:
        row=c.execute("SELECT * FROM billing_reconciliations WHERE id=? AND status='pending'",(rid,)).fetchone()
    if not row:
        await update.effective_message.reply_text("مورد باز با این شناسه پیدا نشد."); return
    if row['delivered'] and row['final_tenths'] is not None and row['hold_id'] is not None:
        ok, shortfall=wallet_settle(row['user_id'],row['reserved_tenths'],row['final_tenths'],row['kind'],f"Admin reconciliation #{rid}; {row['detail']}",hold_id=row['hold_id'])
        if not ok:
            await update.effective_message.reply_text(f"تسویه هنوز ممکن نیست؛ کسری موجودی: {shortfall/10:.1f} توکن. کاربر باید کیف پول را شارژ کند."); return
        with db() as c:
            c.execute("UPDATE billing_reconciliations SET status='resolved',resolved_at=? WHERE id=? AND status='pending'",(datetime.now(timezone.utc).isoformat(),rid))
        if row['actual_cost_toman'] is not None:
            record_paid_ledger(row['user_id'],row['kind'],row['model'],'admin_reconciliation',row['final_tenths'],row['detail'],actual_provider_cost_toman=row['actual_cost_toman'])
        await update.effective_message.reply_text(f"مورد #{rid} تسویه شد."); return
    usage=json.loads(row['usage_json'] or '{}')
    if row['kind']=='text':
        cost,source,note=await resolve_kaya_charge(row['user_id'],row['model'],usage,datetime.fromisoformat(row['started_at']) if row['started_at'] else datetime.now(timezone.utc)-timedelta(minutes=10),row['response_id'])
        actual_cost=None
        m=re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)",str(note))
        if m: actual_cost=float(m.group(1))
    else:
        cost,source,note,credits,actual_cost,request_id=await resolve_kaya_image_charge(row['user_id'],row['model'],usage,
            before_total=row['before_total'],after_total=row['after_total'],
            started_at=datetime.fromisoformat(row['started_at']) if row['started_at'] else datetime.now(timezone.utc)-timedelta(minutes=10))
    if cost is None:
        await update.effective_message.reply_text(f"هزینه واقعی هنوز قابل تأیید نیست. مورد #{rid} باز ماند. هیچ مبلغ تخمینی ثبت نشد."); return
    # Requests withheld because their cost was unknown are refunded, never charged after failed delivery.
    if row['hold_id'] is not None:
        wallet_refund(row['user_id'],row['reserved_tenths'],row['kind'],f"بازگشت رزرو پس از تطبیق مالی #{rid}",refund_key=f"reconcile_refund:{rid}",hold_id=row['hold_id'],resolve_reconciliation=False)
    with db() as c:
        c.execute("UPDATE billing_reconciliations SET status='resolved',final_tenths=?,actual_cost_toman=?,detail=?,resolved_at=? WHERE id=? AND status='pending'",
                  (int(cost),actual_cost,(str(source)+"; "+str(note))[:1000],datetime.now(timezone.utc).isoformat(),rid))
    await update.effective_message.reply_text(f"هزینه واقعی مورد #{rid} با منبع {source} تطبیق شد. چون خروجی تحویل نشده بود، از کاربر هزینه‌ای کسر نشد.")

async def on_error(update, context):
    if "Message is not modified" in str(context.error):
        return  # the same button was tapped twice
    logging.getLogger("drn").error("Unhandled error", exc_info=context.error)

def claim_horde_job(job_id) -> bool:
    with db() as c:
        return c.execute("UPDATE horde_jobs SET status='delivering' WHERE job_id=? AND status='pending'", (job_id,)).rowcount == 1

def release_horde_job(job_id):
    with db() as c:
        c.execute("UPDATE horde_jobs SET status='pending' WHERE job_id=? AND status='delivering'", (job_id,))

def fail_horde_job(job, detail):
    """Close a failed job and give today's free quota back."""
    finish_horde_job(job["job_id"], "error", detail)
    created = datetime.fromisoformat(job["created_at"]) + timedelta(hours=3, minutes=30)
    with db() as c:
        # Refund the quota against the same Tehran calendar day on which
        # the image request was created. Do not compare it with today's date:
        # delayed failures must still refund the original reservation.
        c.execute("UPDATE free_usage SET count=MAX(0,count-1) WHERE user_id=? AND day=? AND kind='image'",
                  (job["user_id"], str(created.date())))

async def deliver_horde_jobs(app):
    with db() as c:
        jobs = c.execute("SELECT * FROM horde_jobs WHERE status='pending' ORDER BY RANDOM() LIMIT 10").fetchall()
    for job in jobs:
        job_id = job["job_id"]
        if not claim_horde_job(job_id):
            continue
        lang = get_user_lang(int(job["user_id"]))
        try:
            result = await horde_check_job(job_id)
            age = datetime.now(timezone.utc) - datetime.fromisoformat(job["created_at"])
            if result["state"] == "faulted" or (result["state"] == "pending" and age > timedelta(hours=24)):
                detail = result.get("detail") or ("Timed out" if lang == "en" else "مهلت تمام شد")
                fail_horde_job(job, detail)
                await app.bot.send_message(chat_id=job["chat_id"], text=t(lang, "jobs_failed", job_id=job_id, detail=localize_error(detail, lang)[:700]))
            elif result["state"] != "pending":
                img = result["image"]
                if img.startswith("data:"):
                    import base64
                    from io import BytesIO
                    img = BytesIO(base64.b64decode(img.split(",", 1)[1]))
                await app.bot.send_photo(chat_id=job["chat_id"], photo=img, caption=t(lang, "jobs_done_cap", job_id=job_id))
                finish_horde_job(job_id, "ok", f"job={job_id}; delivered automatically")
        except Exception:
            logging.getLogger("drn").warning("queued image %s not delivered yet", job_id, exc_info=True)
        finally:
            release_horde_job(job_id)  # no effect once finished

async def horde_delivery_loop(app):
    while True:
        await asyncio.sleep(30)
        try:
            await deliver_horde_jobs(app)
        except Exception:
            logging.getLogger("drn").exception("horde delivery failed")

async def jobs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    lang = get_user_lang(user_id, context)
    jobs = pending_horde_jobs(user_id)
    if not jobs:
        await update.message.reply_text(t(lang, "jobs_none"))
        return
    await update.message.reply_text(t(lang, "jobs_checking", count=len(jobs)))
    for job in jobs[:5]:
        job_id = job["job_id"]
        if not claim_horde_job(job_id):
            continue
        try:
            result = await horde_check_job(job_id)
            if result["state"] == "pending":
                bits = []
                if result.get("queue_position") is not None:
                    bits.append(("Queue: " if lang == "en" else "جایگاه صف: ") + str(result["queue_position"]))
                if result.get("waiting") is not None:
                    bits.append(("Waiting: " if lang == "en" else "منتظر: ") + str(result["waiting"]))
                if result.get("processing") is not None:
                    bits.append(("Processing: " if lang == "en" else "در حال پردازش: ") + str(result["processing"]))
                suffix = " | ".join(bits) or ("Still queued" if lang == "en" else "هنوز در صف/پردازش است")
                await update.message.reply_text(t(lang, "jobs_pending", job_id=job_id, suffix=suffix))
            elif result["state"] == "faulted":
                detail = result.get("detail", "Unknown" if lang == "en" else "علت نامشخص")
                fail_horde_job(job, detail)
                await update.message.reply_text(t(lang, "jobs_failed", job_id=job_id, detail=localize_error(detail, lang)[:700]))
            else:
                img = result["image"]
                cap = t(lang, "jobs_done_cap", job_id=job_id)
                if img.startswith(("http://", "https://")):
                    await update.message.reply_photo(photo=img, caption=cap)
                elif img.startswith("data:"):
                    import base64
                    from io import BytesIO
                    raw = base64.b64decode(img.split(",", 1)[1])
                    await update.message.reply_photo(photo=BytesIO(raw), caption=cap)
                else:
                    await update.message.reply_text(t(lang, "jobs_unknown_fmt", job_id=job_id))
                finish_horde_job(job_id, "ok", f"job={job_id}; delivered via /jobs")
        except Exception as e:
            await update.message.reply_text(t(lang, "jobs_err", job_id=job_id, err=localize_error(e, lang)[:700]))
        finally:
            release_horde_job(job_id)

KEEP_HISTORY = os.getenv("KEEP_HISTORY", "1").strip() != "0"

def get_history(context, user_id, provider):
    """In-memory history for this provider, restored from the database after a restart."""
    histories = context.user_data.setdefault("history", {})
    if provider not in histories:
        rows = []
        if KEEP_HISTORY:
            cutoff = time.time() - PROMPT_KEEP_DAYS * 86400
            with db() as c:
                rows = c.execute("SELECT role, content FROM chat_history WHERE user_id=? AND provider=? AND ts>? "
                                 "ORDER BY id DESC LIMIT 12", (user_id, provider, cutoff)).fetchall()
        histories[provider] = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
        trim_history(histories[provider])
    return histories[provider]

def save_history(user_id, provider, prompt, answer):
    if not KEEP_HISTORY:
        return
    try:
        with db() as c:
            c.executemany("INSERT INTO chat_history(user_id,provider,role,content,ts) VALUES(?,?,?,?,?)",
                          [(user_id, provider, "user", prompt, time.time()),
                           (user_id, provider, "assistant", answer, time.time())])
            c.execute("DELETE FROM chat_history WHERE user_id=? AND provider=? AND id NOT IN "
                      "(SELECT id FROM chat_history WHERE user_id=? AND provider=? ORDER BY id DESC LIMIT 12)",
                      (user_id, provider, user_id, provider))
    except sqlite3.Error:
        logging.getLogger("drn").exception("could not save chat history")

def clear_history(context, user_id):
    context.user_data["history"] = {}
    with db() as c:
        c.execute("DELETE FROM chat_history WHERE user_id=?", (user_id,))

async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(update.effective_user.id, context) if update.effective_user else "fa"
    clear_history(context, update.effective_user.id)
    await update.message.reply_text(t(lang, "reset_done"))




# ADMIN_PANEL_V246
_admin_id_raw = os.getenv("ADMIN_ID", "").strip()
if not _admin_id_raw:
    raise RuntimeError("ADMIN_ID در فایل .env تنظیم نشده است.")
ADMIN_ID = int(_admin_id_raw)

ADMIN_SESSION_SECONDS = 7 * 24 * 60 * 60  # password is asked again after one week

def _admin_password_fingerprint() -> str:
    # Changing ADMIN_PASSWORD in .env invalidates the saved session.
    return hmac.new(BOT_TOKEN.encode(), ADMIN_PASSWORD.encode(), "sha256").hexdigest()

def admin_session_active(user_id: int) -> bool:
    if user_id != ADMIN_ID or not ADMIN_PASSWORD:
        return False
    with db() as c:
        r = c.execute("SELECT expires_at, pw_hash FROM admin_sessions WHERE user_id=?", (user_id,)).fetchone()
    return bool(r) and time.time() < r[0] and hmac.compare_digest(r[1], _admin_password_fingerprint())

def admin_session_start(user_id: int):
    with db() as c:
        c.execute(
            "INSERT INTO admin_sessions(user_id, expires_at, pw_hash) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at, pw_hash=excluded.pw_hash",
            (user_id, time.time() + ADMIN_SESSION_SECONDS, _admin_password_fingerprint()),
        )

def init_admin_db():
    with db() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            provider TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL
        )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS chat_history_user ON chat_history(user_id, provider, id)")
        c.execute("""
        CREATE TABLE IF NOT EXISTS wallet_holds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, tenths INTEGER NOT NULL,
            kind TEXT NOT NULL, created_at TEXT NOT NULL
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS admin_sessions (
            user_id INTEGER PRIMARY KEY,
            expires_at REAL NOT NULL,
            pw_hash TEXT NOT NULL
        )
        """)
        c.execute("""
        CREATE TABLE IF NOT EXISTS bot_users (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL
        )
        """)

        c.execute("""CREATE TABLE IF NOT EXISTS subscription_admin_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, action TEXT NOT NULL,
            old_plan TEXT NOT NULL DEFAULT 'free', new_plan TEXT NOT NULL DEFAULT 'free',
            details TEXT DEFAULT '', created_at TEXT NOT NULL)""")
        # Every administrator-issued subscription grant has its own ledger row.
        # The unique row ID makes wallet credit idempotent and auditable.
        c.execute("""CREATE TABLE IF NOT EXISTS admin_subscription_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, plan TEXT NOT NULL,
            wallet_tenths INTEGER NOT NULL, created_at TEXT NOT NULL
        )""")

        # Import historical users that exist in the usage database.
        old_users = c.execute("""
            SELECT user_id, MIN(ts), MAX(ts)
            FROM usage
            WHERE user_id IS NOT NULL
            GROUP BY user_id
        """).fetchall()

        for uid, first_ts, last_ts in old_users:
            try:
                first = datetime.fromisoformat(str(first_ts).replace("Z", "+00:00")).timestamp()
                last = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue

            c.execute("""
                INSERT INTO bot_users(user_id, username, first_name, first_seen, last_seen)
                VALUES(?, '', '', ?, ?)
                ON CONFLICT(user_id) DO NOTHING
            """, (uid, first, last))

async def track_all_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return

    now = time.time()
    with db() as c:
        c.execute("""
        INSERT INTO bot_users(user_id, username, first_name, first_seen, last_seen)
        VALUES(?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
          username=excluded.username,
          first_name=excluded.first_name,
          last_seen=excluded.last_seen
        """, (
            user.id, user.username or "", user.first_name or "", now, now
        ))


ADMIN_COMMANDS_HELP = [
    ("/admin", "پنل مدیریت و آمار کاربران", "نمایش آمار کاربران (کل، ۲۴ ساعته، ۷ روزه، ۳۰ روزه)، تعداد درخواست‌ها و فهرست آخرین کاربران فعال."),
    ("/help_admin", "راهنمای کامل دستورات مدیریت", "نمایش فهرست تمام دستورات و قابلیت‌های مدیریت همراه با توضیح کاربرد هر کدام."),
    ("/backup", "بک‌آپ فوری دیتابیس", "ایجاد نسخه پشتیبان SQLite از دیتابیس فعلی و ارسال فایل آن به ادمین."),
    ("/health", "وضعیت سلامت سیستم", "بررسی سریع وضعیت دیتابیس، درگاه پرداخت، صف فاکتورها، سن بک‌آپ، وضعیت همگام‌سازی قیمت KayaAI و قانون سود."),
    ("/syncprices", "همگام‌سازی کاتالوگ و نرخ تبدیل", "به‌روزرسانی کاتالوگ مدل‌ها و نرخ تبدیل معتبر KayaAI برای محاسبه هزینه مصرف توکن‌ها."),
    ("/probeimagecost", "کالیبراسیون واقعی هزینه تصویر", "با تأیید صریح ادمین، یک تصویر آزمایشی از مدل مشخص‌شده تولید می‌کند تا هزینه واقعی KayaAI ثبت شود؛ این آزمایش از اعتبار KayaAI مصرف می‌کند."),
]

def admin_panel_keyboard(lang="fa"):
    is_en = (lang == "en")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📖 Admin Commands Guide" if is_en else "راهنمای 📖 کامل دستورات مدیریت", callback_data="admin:help")],
        [InlineKeyboardButton("🔄 Refresh Stats" if is_en else "تازه‌سازی 🔄 آمار", callback_data="admin:refresh")],
        [InlineKeyboardButton("💾 Backup" if is_en else "بک‌آپ 💾 فوری", callback_data="admin:backup")],
        [InlineKeyboardButton("🩺 Health" if is_en else "سلامت 🩺 سیستم", callback_data="admin:health"),
         InlineKeyboardButton("💱 Sync Prices" if is_en else "همگام‌سازی 💱 قیمت", callback_data="admin:syncprices")],
        [InlineKeyboardButton("👑 Manage Subscriptions" if is_en else "مدیریت اشتراک کاربران 👑", callback_data="admin:subs:page:0")],
        [InlineKeyboardButton(t(lang, "main_menu_btn"), callback_data="home")],
    ])


def _admin_subscription_list(page=0, lang="fa"):
    page=max(0,int(page)); size=8; offset=page*size
    with db() as c:
        total=c.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
        rows=c.execute("""SELECT u.user_id,u.username,u.first_name,s.plan,s.expires_at
            FROM bot_users u LEFT JOIN subscriptions s ON s.user_id=u.user_id AND s.expires_at>?
            ORDER BY u.last_seen DESC LIMIT ? OFFSET ?""",(datetime.now(timezone.utc).isoformat(),size,offset)).fetchall()
    buttons=[]
    for r in rows:
        plan=normalize_subscription_plan(r["plan"]).upper(); name=(r["first_name"] or r["username"] or str(r["user_id"]))[:22]
        buttons.append([InlineKeyboardButton(f"{name} · {plan} · {r['user_id']}",callback_data=f"admin:subuser:{r['user_id']}")])
    nav=[]
    if page: nav.append(InlineKeyboardButton("⬅️ قبلی" if lang!="en" else "⬅️ Previous",callback_data=f"admin:subs:page:{page-1}"))
    if offset+size<total: nav.append(InlineKeyboardButton("بعدی ➡️" if lang!="en" else "Next ➡️",callback_data=f"admin:subs:page:{page+1}"))
    if nav: buttons.append(nav)
    buttons.append([InlineKeyboardButton("↩️ پنل مدیریت" if lang!="en" else "↩️ Admin panel",callback_data="admin:refresh")])
    title=(f"👑 <b>Subscription management</b>\nUsers: {total}\nPage: {page+1}" if lang=="en" else f"👑 <b>مدیریت اشتراک کاربران</b>\nتعداد کاربران: {total}\nصفحه: {page+1}")
    return title,InlineKeyboardMarkup(buttons)



def _admin_subscription_user(user_id, lang="fa"):
    with db() as c:
        u = c.execute(
            "SELECT user_id,username,first_name FROM bot_users WHERE user_id=?",
            (int(user_id),)
        ).fetchone()
        sub = c.execute(
            "SELECT plan,starts_at,expires_at FROM subscriptions WHERE user_id=?",
            (int(user_id),)
        ).fetchone()

    if not u:
        return None, None

    now = datetime.now(timezone.utc)
    active = False
    if sub:
        try:
            exp = datetime.fromisoformat(str(sub["expires_at"]).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            active = exp > now
        except Exception:
            active = False

    plan = normalize_subscription_plan(str(sub["plan"])) if active else "free"
    expiry = sub["expires_at"][:19].replace("T", " ") if active and plan != "free" else "—"
    name = html_escape(u["first_name"] or "—")
    username = html_escape("@" + u["username"] if u["username"] else "—")

    if lang == "en":
        text = (
            f"👤 <b>User subscription</b>\n"
            f"Name: {name}\nUsername: {username}\n"
            f"ID: <code>{user_id}</code>\n"
            f"Plan: <b>{plan.upper()}</b>\n"
            f"Expires: <b>{html_escape(expiry)}</b>"
        )
        rows = [
            [
                InlineKeyboardButton("🟢 Go · 30 days",
                    callback_data=f"admin:subset:{user_id}:go:30"),
                InlineKeyboardButton("⭐ Plus · 30 days",
                    callback_data=f"admin:subset:{user_id}:plus:30")
            ],
            [InlineKeyboardButton("👑 Pro · 30 days",
                callback_data=f"admin:subset:{user_id}:pro:30")],
            [InlineKeyboardButton("⬇️ Revoke upgrade / Free",
                callback_data=f"admin:subremove:{user_id}")],
            [InlineKeyboardButton("❌ Cancel subscription",
                callback_data=f"admin:subcancel:{user_id}")],
            [InlineKeyboardButton("↩️ User list",
                callback_data="admin:subs:page:0")]
        ]
    else:
        text = (
            f"👤 <b>وضعیت اشتراک کاربر</b>\n"
            f"نام: {name}\nیوزرنیم: {username}\n"
            f"شناسه: <code>{user_id}</code>\n"
            f"اشتراک: <b>{plan.upper()}</b>\n"
            f"انقضا: <b>{html_escape(expiry)}</b>"
        )
        rows = [
            [
                InlineKeyboardButton("🟢 Go · ۳۰ روز",
                    callback_data=f"admin:subset:{user_id}:go:30"),
                InlineKeyboardButton("⭐ Plus · ۳۰ روز",
                    callback_data=f"admin:subset:{user_id}:plus:30")
            ],
            [InlineKeyboardButton("👑 Pro · ۳۰ روز",
                callback_data=f"admin:subset:{user_id}:pro:30")],
            [InlineKeyboardButton("⬇️ حذف ارتقا و بازگشت به Free",
                callback_data=f"admin:subremove:{user_id}")],
            [InlineKeyboardButton("❌ لغو کامل اشتراک",
                callback_data=f"admin:subcancel:{user_id}")],
            [InlineKeyboardButton("↩️ فهرست کاربران",
                callback_data="admin:subs:page:0")]
        ]

    return text, InlineKeyboardMarkup(rows)




async def _admin_apply_subscription_change(q, context, action, user_id, plan=None, days=30):
    aid = q.from_user.id
    lang = get_user_lang(aid, context)
    uid = int(user_id)

    if aid != ADMIN_ID or not admin_session_active(aid):
        await q.answer(t(lang, "admin_denied"), show_alert=False)
        return

    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM bot_users WHERE user_id=?", (uid,)
        ).fetchone()
        sub = c.execute(
            "SELECT plan,starts_at,expires_at FROM subscriptions WHERE user_id=?",
            (uid,)
        ).fetchone()

    if not exists:
        await q.answer("کاربر پیدا نشد." if lang != "en" else "User not found.",
                       show_alert=False)
        return

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    active = False

    if sub:
        try:
            exp = datetime.fromisoformat(str(sub["expires_at"]).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            active = exp > now_dt
        except Exception:
            active = False

    old_plan = normalize_subscription_plan(sub["plan"]) if sub and active else "free"

    if action in ("upgrade", "change_plan"):
        if plan not in ("go", "plus", "pro") or int(days) != 30:
            await q.answer("درخواست نامعتبر است." if lang != "en" else "Invalid request.",
                           show_alert=False)
            return

        # Active subscription: change tier only; preserve starts_at/ expires_at.
        # Free or expired subscription: start a new 30-day period.
        preserved = bool(sub and active)
        subscription_set_plan(uid, plan, 30, preserve_expiry=True)
        new_plan = plan

        # Admin assignment changes entitlement only. The audit row is retained
        # with a zero wallet grant; subscription quotas cover customer usage.
        grant_now = datetime.now(timezone.utc).isoformat()
        with db() as c:
            c.execute(
                "INSERT INTO admin_subscription_grants(admin_id,user_id,plan,wallet_tenths,created_at) VALUES(?,?,?,?,?)",
                (aid, uid, plan, 0, grant_now)
            )
        grant_tokens = 0.0

        if preserved:
            expiry_text = str(sub["expires_at"])[:19].replace("T", " ")
            fa = (
                f"🎉 پلن اشتراک شما توسط مدیریت به <b>{plan.upper()}</b> تغییر کرد.\n"
                f"تاریخ انقضای قبلی حفظ شد: <b>{html_escape(expiry_text)}</b>\n"
                f"مصرف مدل‌ها از سهمیه روزانه پلن جدید انجام می‌شود؛ کیف پول شارژ نمی‌شود."
            )
            en = (
                f"🎉 Your subscription tier was changed to <b>{plan.upper()}</b> "
                f"by the administrator. Your original expiration date "
                f"({html_escape(expiry_text)}) was preserved. Usage is included in the new plan quotas; no wallet credit was issued."
            )
            details = "active_tier_change; expiry_preserved; subscription_quota_only"
            event_action = "change_plan"
        else:
            fa = (
                f"🎉 اشتراک شما توسط مدیریت به <b>{plan.upper()}</b> ارتقا یافت.\n"
                f"مدت اعتبار: ۳۰ روز از امروز.\nمصرف از سهمیه روزانه انجام می‌شود؛ کیف پول شارژ نمی‌شود."
            )
            en = (
                f"🎉 Your subscription was upgraded to <b>{plan.upper()}</b> "
                f"by the administrator for 30 days starting today. Usage is included in rolling usage credits; no wallet credit was issued."
            )
            details = "new_30_day_admin_grant; subscription_quota_only"
            event_action = "change_plan"

    elif action in ("revoke", "cancel"):
        # Delete only the subscription row. Wallets and ledgers remain untouched.
        with db() as c:
            c.execute("DELETE FROM subscriptions WHERE user_id=?", (uid,))

        new_plan = "free"
        details = "administrator action; wallet untouched"
        event_action = action

        if action == "revoke":
            fa = "ℹ️ ارتقای اشتراک شما برداشته شد و حساب به پلن رایگان برگشت."
            en = "ℹ️ Your subscription upgrade was revoked. Your account is now on the Free plan."
        else:
            fa = "❌ اشتراک شما توسط مدیریت لغو شد. حساب اکنون روی پلن رایگان است."
            en = "❌ Your subscription was cancelled by the administrator. Your account is now on the Free plan."
    else:
        await q.answer("درخواست نامعتبر است." if lang != "en" else "Invalid action.",
                       show_alert=False)
        return

    with db() as c:
        c.execute(
            "INSERT INTO subscription_admin_events "
            "(admin_id,user_id,action,old_plan,new_plan,details,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (aid, uid, event_action, old_plan, new_plan, details, now)
        )

    try:
        await context.bot.send_message(
            chat_id=uid,
            text=fa if get_user_lang(uid) != "en" else en,
            parse_mode="HTML"
        )
        delivery = "\nپیام کاربر ارسال شد." if lang != "en" else "\nUser notification sent."
    except Exception:
        delivery = (
            "\n⚠️ تغییر اعمال شد اما ارسال پیام به کاربر ناموفق بود."
            if lang != "en"
            else "\n⚠️ Change applied, but Telegram could not deliver the message."
        )

    await q.answer("انجام شد" if lang != "en" else "Updated")
    await q.edit_message_text(
        f"User <code>{uid}</code>: <b>{old_plan.upper()} → {new_plan.upper()}</b>{delivery}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "↩️ فهرست اشتراک‌ها" if lang != "en" else "↩️ Subscriptions",
                callback_data="admin:subs:page:0"
            )],
            [InlineKeyboardButton(
                "پنل مدیریت" if lang != "en" else "Admin panel",
                callback_data="admin:refresh"
            )]
        ])
    )



def admin_commands_help_text(lang="fa"):
    is_en = (lang == "en")
    lines = [
        f"📖 <b>{'Admin Commands & Features Guide' if is_en else 'راهنمای کامل دستورات و قابلیت‌های مدیریت'} (v{BOT_VERSION})</b>",
        "",
    ]
    # Keep every command as its own readable paragraph in Telegram.
    for cmd, title, desc in ADMIN_COMMANDS_HELP:
        lines.append(f"• <code>{html_escape(cmd)}</code> — <b>{html_escape(title)}</b>\n  {html_escape(desc)}")
        lines.append("")

    lines.extend([
        "⚙️ <b>Background Jobs:</b>" if is_en else "<b>قابلیت‌های ⚙️ خودکار پس‌زمینه:</b>",
        "",
        "• Daily automated database backup to admin." if is_en else "• بک‌آپ خودکار روزانه و ارسال به ادمین (در صورت فعال بودن).",
        "",
        "• Credit monitoring & low-balance alerts." if is_en else "• پایش اعتبار KayaAI و هشدار کمبود اعتبار.",
        "",
        "• Pending payment reminders, wallet billing reconciliation (/billing_pending, /billing_reconcile ID) & expired data cleanup." if is_en else "• یادآوری پرداخت‌ها، تطبیق مالی کیف پول (/billing_pending و /billing_reconcile ID) و پاک‌سازی داده‌های منقضی.",
    ])
    return "\n".join(lines)


def _admin_stats_text(lang="fa"):
    is_en = (lang == "en")
    now = time.time()
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
        day = c.execute("SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?", (now - 86400,)).fetchone()[0]
        week = c.execute("SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?", (now - 7 * 86400,)).fetchone()[0]
        month = c.execute("SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?", (now - 30 * 86400,)).fetchone()[0]
        requests = c.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
        pending_payments = c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='review'").fetchone()[0]
        rows = c.execute("""
            SELECT u.user_id, u.username, u.first_name, u.last_seen,
                   COUNT(x.id) AS requests
            FROM bot_users u
            LEFT JOIN usage x ON x.user_id=u.user_id
            GROUP BY u.user_id
            ORDER BY u.last_seen DESC
            LIMIT 15
        """).fetchall()

    def ago(ts):
        seconds = max(0, int(now - ts))
        if seconds < 60:
            return "just now" if is_en else "همین الان"
        if seconds < 3600:
            return f"{seconds // 60}m ago" if is_en else f"{seconds // 60} دقیقه پیش"
        if seconds < 86400:
            return f"{seconds // 3600}h ago" if is_en else f"{seconds // 3600} ساعت پیش"
        return f"{seconds // 86400}d ago" if is_en else f"{seconds // 86400} روز پیش"

    lines = [
        f"🔐 {'Admin Panel' if is_en else 'پنل مدیریت ربات'} (v{BOT_VERSION})",
        "",
        f"👥 {'Total users' if is_en else 'کل کاربران ثبت‌شده'}: {total}",
        f"🟢 {'Active 24h' if is_en else 'فعال در ۲۴ ساعت اخیر'}: {day}",
        f"📅 {'Active 7d' if is_en else 'فعال در ۷ روز اخیر'}: {week}",
        f"🗓 {'Active 30d' if is_en else 'فعال در ۳۰ روز اخیر'}: {month}",
        f"📨 {'Total requests' if is_en else 'کل درخواست‌های ثبت‌شده'}: {requests}",
        f"💳 {'Pending payments' if is_en else 'پرداخت‌های در انتظار بررسی'}: {pending_payments}",
        "",
        "👤 Recent users:" if is_en else "آخرین 👤 کاربران:",
    ]
    for i, r in enumerate(rows, 1):
        name = r["first_name"] or ("No name" if is_en else "بدون نام")
        username = "@" + r["username"] if r["username"] else ("no username" if is_en else "بدون یوزرنیم")
        lines.append(
            f"{i}. {name} | {username}\n"
            f"{'ID' if is_en else 'شناسه'}: {r['user_id']} | {'Req' if is_en else 'درخواست'}: {r['requests']}\n"
            f"{'Last active' if is_en else 'آخرین فعالیت'}: {ago(r['last_seen'])}"
        )
    lines.extend(["", "Historical user stats require prior database records." if is_en else "آمار کاربران قدیمی فقط در صورت وجود اطلاعات قبلی در دیتابیس قابل بازیابی است."])
    return "\n".join(lines)


async def show_admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        await update.effective_message.reply_text("دسترسی ⛔ غیرمجاز.")
        return

    now = time.time()
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
        day = c.execute(
            "SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?",
            (now - 86400,)
        ).fetchone()[0]
        week = c.execute(
            "SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?",
            (now - 7 * 86400,)
        ).fetchone()[0]
        month = c.execute(
            "SELECT COUNT(*) FROM bot_users WHERE last_seen >= ?",
            (now - 30 * 86400,)
        ).fetchone()[0]
        requests = c.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
        pending_payments = c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='review'").fetchone()[0]

        rows = c.execute("""
            SELECT u.user_id, u.username, u.first_name, u.last_seen,
                   COUNT(x.id) AS requests
            FROM bot_users u
            LEFT JOIN usage x ON x.user_id=u.user_id
            GROUP BY u.user_id
            ORDER BY u.last_seen DESC
            LIMIT 15
        """).fetchall()

    def ago(ts):
        seconds = max(0, int(now - ts))
        if seconds < 60:
            return "همین الان"
        if seconds < 3600:
            return f"{seconds // 60} دقیقه پیش"
        if seconds < 86400:
            return f"{seconds // 3600} ساعت پیش"
        return f"{seconds // 86400} روز پیش"

    lines = [
        "پنل 🔐 مدیریت ربات",
        "",
        f"کل 👥 کاربران ثبت‌شده: {total}",
        f"فعال 🟢 در ۲۴ ساعت اخیر: {day}",
        f"فعال 📅 در ۷ روز اخیر: {week}",
        f"فعال 🗓 در ۳۰ روز اخیر: {month}",
        f"کل 📨 درخواست‌های ثبت‌شده: {requests}",
        f"پرداخت‌های 💳 در انتظار بررسی: {pending_payments}",
        "",
        "آخرین 👤 کاربران:"
    ]

    for i, r in enumerate(rows, 1):
        name = r["first_name"] or "بدون نام"
        username = "@" + r["username"] if r["username"] else "بدون یوزرنیم"
        lines.append(
            f"{i}. {name} | {username}\n"
            f"شناسه: {r['user_id']} | درخواست: {r['requests']}\n"
            f"آخرین فعالیت: {ago(r['last_seen'])}"
        )

    lines.extend([
        "",
        "آمار کاربران قدیمی فقط در صورت وجود اطلاعات قبلی در دیتابیس قابل بازیابی است."
    ])
    lang = get_user_lang(user.id, context)
    await update.effective_message.reply_text(_admin_stats_text(lang=lang), reply_markup=admin_panel_keyboard(lang=lang))


async def ask_admin_password(update, context):
    user = update.effective_user
    lang = get_user_lang(user.id, context)
    context.user_data["mode"] = None
    context.user_data["awaiting_promo_code"] = False
    context.user_data["awaiting_admin_password"] = bool(ADMIN_PASSWORD)
    await update.effective_message.reply_text(t(lang, "admin_pw_prompt" if ADMIN_PASSWORD else "admin_pw_missing"))

def admin_session_required(handler):
    async def wrapped(update, context):
        user = update.effective_user
        if user and user.id == ADMIN_ID and not admin_session_active(user.id):
            await ask_admin_password(update, context)
            return
        await handler(update, context)
    return wrapped

async def help_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_user_lang(update.effective_user.id, context) if update.effective_user else "fa"
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text(t(lang, "admin_denied"))
        return
    await update.effective_message.reply_text(
        admin_commands_help_text(lang=lang),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔐 Admin Panel" if lang == "en" else "پنل 🔐 مدیریت", callback_data="admin:refresh")]]),
    )

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_user_lang(user.id, context) if user else "fa"
    if not user or user.id != ADMIN_ID:
        await update.effective_message.reply_text(t(lang, "admin_denied"))
        return

    if admin_session_active(user.id):
        context.user_data["awaiting_admin_password"] = False
        context.user_data["mode"] = None
        await show_admin_panel(update, context)
        return

    context.user_data["awaiting_admin_password"] = True
    await update.effective_message.reply_text(t(lang, "admin_pw_prompt"))


SUPPORT_CONTACT = os.getenv("SUPPORT_CONTACT", "@Drnqx").strip()
REFUND_POLICY = os.getenv("REFUND_POLICY", "موجودی استفاده‌نشده با درخواست به پشتیبانی بررسی می‌شود.").strip()
BACKUP_DIR = os.getenv("BACKUP_DIR", "backups").strip()
BACKUP_KEEP = max(1, int(os.getenv("BACKUP_KEEP", "7")))
BACKUP_TO_TELEGRAM = os.getenv("BACKUP_TO_TELEGRAM", "1").strip() != "0"
KAYA_LOW_CREDITS = float(os.getenv("KAYA_LOW_CREDITS", "200"))
PAYMENT_EXPIRE_HOURS = max(1, int(os.getenv("PAYMENT_EXPIRE_HOURS", "24")))
PROMPT_KEEP_DAYS = max(1, int(os.getenv("PROMPT_KEEP_DAYS", "7")))

def terms_text(lang="fa"):
    if lang == "en":
        return (
            "📜 <b>Drn AI Terms, Pricing & Privacy</b>\n\n"
            "🔹 <b>Subscriptions & Usage Credits</b>\n"
            "Free, Go, Plus and Pro are the four supported tiers. Go, Plus and Pro are 30-day subscriptions. Paid model usage is included in each plan's daily text, image-analysis and image-generation quotas; there is no customer wallet or per-request token debit.\n\n"
            "🔹 <b>Stored Data</b>\n"
            "Account identity, subscription status, service usage statistics and historical financial records are retained for support, security and audit. Historical wallet transactions and paid ledgers are not deleted. "
            f"Free image prompts are retained up to {PROMPT_KEEP_DAYS} days.\n\n"
            "🔹 <b>Chat Privacy</b>\n"
            f"Recent chat history is stored for up to {PROMPT_KEEP_DAYS} days so chats survive restarts; /reset or the Reset chat button deletes it. Do not send passwords or sensitive data.\n\n"
            "🔹 <b>Acceptable Use</b>\n"
            "Abuse or illegal activity may result in account suspension.\n\n"
            f"💬 <b>Support:</b> {SUPPORT_CONTACT}"
        )
    return (
        "<b>قوانین، 📜 سهمیه مصرف و حریم خصوصی Drn AI</b>\n\n"
        "<b>اشتراک 🔹 و سهمیه روزانه</b>\n"
        "چهار پلن پشتیبانی‌شده FREE، GO، PLUS و PRO هستند. اشتراک‌های GO، PLUS و PRO سی‌روزه‌اند. مصرف مدل‌های پولی از اعتبار وزنی مشترک برای چت، تحلیل تصویر و تولید تصویر انجام می‌شود؛ کیف پول و کسر توکن به‌ازای هر درخواست برای مشتری فعال نیست.\n\n"
        "<b>اطلاعات 🔹 ذخیره‌شده</b>\n"
        "شناسه حساب، وضعیت اشتراک، آمار استفاده و سوابق مالی برای پشتیبانی، امنیت و حسابرسی نگهداری می‌شوند. سوابق تاریخی تراکنش‌ها و دفتر مالی حذف نمی‌شوند. "
        f"متن درخواست تصویر رایگان حداکثر {PROMPT_KEEP_DAYS} روز ذخیره می‌شود.\n\n"
        "<b>حریم 🔹 خصوصی گفت‌وگوها</b>\n"
        f"آخرین پیام‌های گفت‌وگو حداکثر {PROMPT_KEEP_DAYS} روز ذخیره می‌شوند تا با ری‌استارت از بین نروند؛ با /reset یا دکمه «پاک کردن گفت‌وگو و شروع از اول» پاک می‌شوند. از ارسال رمز عبور، کارت بانکی یا اطلاعات حساس خودداری کن.\n\n"
        "<b>شرایط 🔹 استفاده</b>\n"
        "سوءاستفاده یا فعالیت غیرقانونی منجر به مسدود شدن حساب می‌شود.\n\n"
        f"<b>پشتیبانی 💬:</b> {SUPPORT_CONTACT}"
    )

async def terms_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(uid, context)
    await update.effective_message.reply_text(terms_text(lang=lang), parse_mode="HTML")

def make_backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f"bot_usage_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sqlite3")
    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
        try:
            dst.execute("PRAGMA secure_delete=ON")
            dst.execute("DELETE FROM chat_history")
            dst.commit()
            dst.execute("VACUUM")
        except sqlite3.OperationalError:
            pass
    finally:
        dst.close(); src.close()
    for old in sorted(glob.glob(os.path.join(BACKUP_DIR, "bot_usage_*.sqlite3")))[:-BACKUP_KEEP]:
        try: os.remove(old)
        except OSError: pass
    return path

def newest_backup_age(now=None):
    files = glob.glob(os.path.join(BACKUP_DIR, "bot_usage_*.sqlite3"))
    if not files:
        return None
    return (now or time.time()) - max(os.path.getmtime(f) for f in files)

async def notify_admin(app, text):
    try:
        await app.bot.send_message(chat_id=ADMIN_ID, text=text)
    except Exception:
        logging.getLogger("drn").exception("notify_admin failed")

async def send_backup(app, path):
    if os.path.getsize(path) > 45 * 1024 * 1024:
        await notify_admin(app, "فایل ⚠️ بک‌آپ بزرگ‌تر از ۴۵ مگابایت است و ارسال نشد؛ نسخه محلی ذخیره شد: " + path)
        return
    encrypted = None
    if os.getenv("BACKUP_PASSWORD", "").strip():
        try:
            encrypted = path + ".enc"
            await asyncio.to_thread(subprocess.run, ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-in", path,
                                                     "-out", encrypted, "-pass", "env:BACKUP_PASSWORD"],
                                    check=True, capture_output=True)
        except Exception:
            logging.getLogger("drn").exception("backup encryption failed")
            await notify_admin(app, "رمزگذاری ⚠️ بک‌آپ انجام نشد و فایل ارسال نشد. openssl را نصب کن: pkg install openssl-tool")
            return
        path = encrypted
    try:
        with open(path, "rb") as f:
            await app.bot.send_document(chat_id=ADMIN_ID, document=f, filename=os.path.basename(path),
                                        caption="بک‌آپ 💾 دیتابیس Drn AI (حاوی اطلاعات کاربران؛ محرمانه نگه دار)")
    except Exception:
        logging.getLogger("drn").exception("send_backup failed")
    finally:
        if encrypted and os.path.exists(encrypted):
            os.remove(encrypted)

async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(uid, context)
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text(t(lang, "admin_denied"))
        return
    if lang == "en":
        path = await asyncio.to_thread(make_backup); await send_backup(context.application, path); await update.effective_message.reply_text(t(lang, "admin_backup_done", path=path))
        return
    path = await asyncio.to_thread(make_backup)
    await send_backup(context.application, path)
    await update.effective_message.reply_text("بک‌آپ ✅ ساخته شد: " + path)



async def promo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("دسترسی ⛔ غیرمجاز.")
        return
    await update.effective_message.reply_text(
        "کدهای هدیه کیف پول غیرفعال‌اند. برای تخفیف اشتراک از سازوکار فاکتور اشتراک استفاده کنید."
    )


async def kaya_account_balance():
    if not KAYA_API_KEY:
        return None
    base = PROVIDERS["kaya"]["base"]
    if base.endswith("/v1"):
        base = base[:-3]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
            r = await client.get(base + "/account", headers={"Authorization": f"Bearer {KAYA_API_KEY}"})
        if r.status_code != 200:
            return None
        return float((r.json().get("credits") or {}).get("balance"))
    except Exception:
        return None

class _KayaCatalogParser(HTMLParser):
    def __init__(self):
        super().__init__(); self.items=[]; self.current=None; self.in_anchor=False
    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            href=dict(attrs).get("href", "")
            self.current={"href":href,"text":""}; self.in_anchor=True
    def handle_data(self, data):
        if self.in_anchor and self.current is not None: self.current["text"] += data + " "
    def handle_endtag(self, tag):
        if tag.lower()=="a" and self.in_anchor:
            if self.current: self.items.append(self.current)
            self.current=None; self.in_anchor=False

def _kaya_digits(value):
    return value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))

# The public catalog is scanned in full (all 562 advertised cards), but only
# these six explicitly approved text IDs may receive a local pricing record.
KAYA_PRICING_TEXT_IDS = {
    "openai/gpt-5-nano",
    "deepseek/deepseek-v4.1-flash-1214",
    "openai/gpt-6-luna",
    "anthropic/claude-haiku-5.5",
    "deepseek/deepseek-v4.1-flash-1017",
    "anthropic/claude-sonnet-5.6",
    "openai/gpt-6.3-astra",
    "anthropic/claude-fable-5.2",
}
KAYA_PRICING_IMAGE_IDS = {
    "google/gemini-3.1-flash-lite-image:batch",
    "google/gemini-nano-banana-3",
    "openai/gpt-5.4-image-2",
}
KAYA_PRICING_IMAGE_ALIASES = {
    "google/gemini-3.1-flash-lite-image": "google/gemini-3.1-flash-lite-image:batch",
}

# Calibrated from controlled successful KayaAI requests: inline upstream USD
# cost matched the account credits.totalUsed delta. This is a measured conversion
# constant (not a model-price estimate); re-probe if KayaAI changes its billing unit.
KAYA_CREDITS_PER_USD = 1020.0
KAYA_VERIFIED_IMAGE_COST_SAMPLES = {
    "google/gemini-3.1-flash-lite-image:batch": {
        "cost_usd": 0.03414675, "credits": 34.8297,
        "observed_at": "2026-12-23T16:21:37.009987+00:00",
        "sample_key": "probe-20261223-gemini-31-flash-lite-image",
    },
    "google/gemini-nano-banana-3": {
        "cost_usd": 0.0400575, "credits": 40.8587,
        "observed_at": "2026-12-23T16:22:18.398345+00:00",
        "sample_key": "probe-20261223-gemini-nano-banana-3",
    },
}


def _kaya_image_catalog_price(card_text):
    """Parse only an amount explicitly associated with a per-image unit."""
    text = _kaya_digits(unescape(str(card_text or ""))).replace("٬", ",")
    number = r"([0-9][0-9,]*(?:\.[0-9]+)?)"
    # Accept both "X credits/image" and "per image: X credits" forms.
    patterns = (
        ("toman", re.compile(number + r"\s*(?:تومان|تومن)\s*(?:/|per|برای\s*هر|به\s*ازای\s*هر)\s*(?:image|تصویر)", re.I)),
        ("credits", re.compile(number + r"\s*(?:اعتبار|credits?)\s*(?:/|per|برای\s*هر|به\s*ازای\s*هر)\s*(?:image|تصویر)", re.I)),
    )
    reverse_patterns = (
        ("toman", re.compile(r"(?:image|تصویر)\s*(?:price|قیمت)?\s*[:：]?\s*" + number + r"\s*(?:تومان|تومن)", re.I)),
        ("credits", re.compile(r"(?:image|تصویر)\s*(?:price|قیمت)?\s*[:：]?\s*" + number + r"\s*(?:اعتبار|credits?)", re.I)),
        ("toman", re.compile(r"(?:per|هر)\s*(?:image|تصویر)\s*[:：]?\s*" + number + r"\s*(?:تومان|تومن)", re.I)),
        ("credits", re.compile(r"(?:per|هر)\s*(?:image|تصویر)\s*[:：]?\s*" + number + r"\s*(?:اعتبار|credits?)", re.I)),
    )
    values = {"toman": None, "credits": None}
    for unit, pattern in patterns + reverse_patterns:
        match = pattern.search(text)
        if match:
            try:
                value = float(match.group(1).replace(",", ""))
                if math.isfinite(value) and value > 0:
                    values[unit] = value
            except (TypeError, ValueError):
                pass
    return values["toman"], values["credits"]

def _kaya_catalog_page_is_optional_404(status_code, url, base_url):
    """Return True only for a missing pagination page, never for the catalog root."""
    return int(status_code) == 404 and url.rstrip("/") != base_url.rstrip("/")


async def sync_kaya_catalog(force=False):
    """Fetch every KayaAI catalog page (/models/page/N) and atomically upsert prices.

    Prices are taken from the public KayaAI catalog (Toman per 1M tokens) and the
    live Toman/credit FX from /pricing. The bot then sells at PROFIT_PERCENT
    (default 25%) margin on top of provider cost.
    """
    from urllib.parse import urljoin
    if not force:
        try:
            with db() as c:
                row = c.execute("SELECT synced_at, status FROM kaya_price_sync WHERE id=1").fetchone()
            if row and row["status"] == "ok" and row["synced_at"]:
                try:
                    synced = datetime.fromisoformat(str(row["synced_at"]).replace("Z", "+00:00"))
                    if synced.tzinfo is None:
                        synced = synced.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - synced).total_seconds()
                    if age < 1800:  # fresher than 30 minutes: skip unless force
                        return True, f"skipped_recent age={int(age)}s"
                except Exception:
                    pass
        except Exception:
            pass
    base_url = "https://kayaai.ir/models"
    headers = {"User-Agent": "DrnAI/3.8 pricing-sync"}
    timeout = httpx.Timeout(35.0, connect=15.0)
    # Seed the known range, then follow any further pagination links discovered
    # in the HTML. A stale final-page URL is handled as an optional 404 below.
    pages = [base_url] + [f"{base_url}/page/{page_no}" for page_no in range(2, 13)]
    seen_pages = set()
    parsed = {}
    image_parsed = {}
    image_price_sources = {}
    image_card_texts = {}
    target_detail_urls = {}
    target_catalog_ids = set()
    catalog_ids = set()
    advertised_total = 0
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
            while pages and len(seen_pages) < 30:
                url = pages.pop(0)
                if url in seen_pages:
                    continue
                response = await client.get(url)
                if _kaya_catalog_page_is_optional_404(response.status_code, url, base_url):
                    logging.getLogger("drn").info("KayaAI pagination page no longer exists (404): %s", url)
                    continue
                response.raise_for_status()
                seen_pages.add(url)
                html = response.text
                parser = _KayaCatalogParser()
                parser.feed(html)

                # The site currently exposes 50 cards per page and uses
                # /models/page/2, not a ?page=2 query string.
                visible_html_text = unescape(re.sub(r"<[^>]+>", " ", html))
                visible_html_text = _kaya_digits(visible_html_text).replace("٬", ",")
                total_match = re.search(r"([0-9][0-9,]*)\s*مدل\s*فعال", visible_html_text)
                if total_match:
                    try:
                        advertised_total = max(advertised_total, int(total_match.group(1).replace(',', '').replace('٬', '')))
                    except ValueError:
                        pass

                for item in parser.items:
                    href = item.get("href", "")
                    if re.search(r"/models/page/\d+", href):
                        next_url = urljoin(url, href)
                        page_match = re.search(r"/models/page/(\d+)", next_url)
                        if page_match and 2 <= int(page_match.group(1)) <= 30 and next_url not in seen_pages and next_url not in pages:
                            pages.append(next_url)
                        continue
                    if not re.search(r"/models/[^/?#]+", href):
                        continue
                    # Count unique canonical Kaya model IDs, not all links under
                    # /models/ (the page also contains related/recommended links).
                    txt = unescape(item.get("text", ""))
                    mid = re.search(r"\b[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.:-]+\b", txt)
                    if not mid:
                        continue
                    raw_model_id = mid.group(0).strip()
                    canonical_id = KAYA_PRICING_IMAGE_ALIASES.get(raw_model_id, raw_model_id)
                    catalog_ids.add(raw_model_id)
                    if canonical_id in KAYA_PRICING_TEXT_IDS or canonical_id in KAYA_PRICING_IMAGE_IDS:
                        target_catalog_ids.add(canonical_id)
                        target_detail_urls[canonical_id] = urljoin(url, href)
                    normalized = _kaya_digits(txt).replace("٬", ",")
                    if canonical_id in KAYA_PRICING_TEXT_IDS:
                        nums = re.findall(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*تومان", normalized)
                        if len(nums) >= 2:
                            def _num(value):
                                return float(value.replace(",", ""))
                            try:
                                input_price, output_price = _num(nums[-2]), _num(nums[-1])
                            except (ValueError, TypeError):
                                input_price = output_price = 0
                            if input_price > 0 and output_price > 0:
                                parsed[canonical_id] = (input_price, output_price)
                    elif canonical_id in KAYA_PRICING_IMAGE_IDS:
                        image_card_texts[canonical_id] = txt[:2000]
                        image_toman, image_credits = _kaya_image_catalog_price(txt)
                        if image_toman or image_credits:
                            image_parsed[canonical_id] = (image_toman, image_credits, txt[:2000])
                            image_price_sources[canonical_id] = "kayaai_models_per_image"

                # The seeded pages cover the previously observed catalog size; discovered links
                # extend scanning when KayaAI adds pages. The allowlist still limits billable models.

            # Some cards expose only the model name while their detail page holds
            # the rate. Fetch detail pages only for the eight allowlisted models;
            # the 562-card catalog scan above remains complete and unrestricted.
            for model_id, detail_url in sorted(target_detail_urls.items()):
                if model_id in parsed or model_id in image_parsed:
                    continue
                try:
                    detail_response = await client.get(detail_url)
                    detail_response.raise_for_status()
                    detail_text = _kaya_digits(unescape(re.sub(r"<[^>]+>", " ", detail_response.text))).replace("٬", ",")
                    if model_id in KAYA_PRICING_TEXT_IDS:
                        nums = re.findall(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*تومان", detail_text)
                        if len(nums) >= 2:
                            values = [float(x.replace(",", "")) for x in nums[-2:]]
                            if all(math.isfinite(x) and x > 0 for x in values):
                                parsed[model_id] = (values[0], values[1])
                    elif model_id in KAYA_PRICING_IMAGE_IDS:
                        image_toman, image_credits = _kaya_image_catalog_price(detail_text)
                        image_card_texts[model_id] = detail_text[:2000]
                        if image_toman or image_credits:
                            image_parsed[model_id] = (image_toman, image_credits, detail_text[:2000])
                            image_price_sources[model_id] = "kayaai_model_detail_per_image"
                except Exception as detail_exc:
                    logging.getLogger("drn").debug("KayaAI target detail fetch failed for %s: %s", model_id, detail_exc)

            # Image cards do not always publish token-style rates. Supplement
            # their catalog data with exact per-request credits from KayaAI's
            # authenticated usage history, keyed by exact model ID and type.
            image_usage_counts = {model_id: 0 for model_id in KAYA_PRICING_IMAGE_IDS}
            if KAYA_API_KEY:
                try:
                    usage_rows = []
                    for offset in range(0, 2000, 100):
                        usage_base = PROVIDERS["kaya"]["base"].rstrip("/")
                        if usage_base.endswith("/v1"):
                            usage_base = usage_base[:-3]
                        usage_response = await client.get(
                            usage_base + "/account/usage?limit=100&offset=" + str(offset),
                            headers={"Authorization": f"Bearer {KAYA_API_KEY}"},
                        )
                        usage_response.raise_for_status()
                        page_rows = (usage_response.json().get("history") or {}).get("items") or []
                        if not isinstance(page_rows, list):
                            raise RuntimeError("invalid KayaAI usage history response")
                        usage_rows.extend(x for x in page_rows if isinstance(x, dict))
                        if len(page_rows) < 100:
                            break
                    usage_aliases = {
                        "google/gemini-3.1-flash-lite-image:batch": {"google/gemini-3.1-flash-lite-image:batch", "google/gemini-3.1-flash-lite-image"},
                        "google/gemini-nano-banana-3": {"google/gemini-nano-banana-3"},
                    }
                    usage_aliases.update(KAYA_MODEL_USAGE_ALIASES)
                    usage_aliases["openai/gpt-5.4-image-2"] = {"openai/gpt-5.4-image-2"}
                    for model_id, aliases_for_model in usage_aliases.items():
                        values = []
                        for usage_item in usage_rows:
                            if not any(kaya_usage_history_matches_model(usage_item, alias) for alias in aliases_for_model):
                                continue
                            if not kaya_usage_history_is_billable(usage_item):
                                continue
                            if not kaya_usage_history_is_recent(usage_item, days=30):
                                continue
                            if not kaya_usage_history_type_matches(usage_item, "image"):
                                continue
                            credits = kaya_usage_history_credits(usage_item)
                            if credits is not None:
                                values.append(credits)
                        image_usage_counts[model_id] = len(values)
                        if len(values) >= 1:
                            previous = image_parsed.get(model_id, (None, None, image_card_texts.get(model_id, "")))
                            # One successful, exact-model, exact-modality row is
                            # sufficient evidence. Use the maximum observed charge.
                            max_credits = max(values)
                            prior_credits = previous[1]
                            if prior_credits is not None:
                                max_credits = max(max_credits, float(prior_credits))
                            image_parsed[model_id] = (previous[0], max_credits, previous[2])
                            image_price_sources[model_id] = "kayaai_usage_history_max_1plus"
                except Exception as usage_exc:
                    logging.getLogger("drn").warning("KayaAI image usage-price sync unavailable: %s", usage_exc)

            # Controlled image probes captured inline upstream USD cost and
            # the matching account totalUsed credit delta. Keep these verified
            # samples in the rolling sample table; they are not dashboard estimates.
            verified_inline_samples = {}
            try:
                sample_cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
                with db() as sample_db:
                    sample_rows = sample_db.execute(
                        "SELECT model,MAX(credits) FROM kaya_image_usage_samples WHERE observed_at>=? GROUP BY model",
                        (sample_cutoff,),
                    ).fetchall()
                for sample_model, sample_credits in sample_rows:
                    if sample_model not in KAYA_PRICING_IMAGE_IDS:
                        continue
                    verified_inline_samples[sample_model] = float(sample_credits)
                    previous = image_parsed.get(sample_model)
                    previous_credits = previous[1] if previous and previous[1] is not None else 0.0
                    selected_credits = max(float(sample_credits), float(previous_credits or 0.0))
                    raw_text = previous[2] if previous else "Verified successful inline USD usage matched to account totalUsed delta."
                    image_parsed[sample_model] = (previous[0] if previous else None, selected_credits, raw_text)
                    if not previous or image_price_sources.get(sample_model) not in {
                        "kayaai_models_per_image", "kayaai_model_detail_per_image"
                    }:
                        image_price_sources[sample_model] = "kayaai_verified_inline_usage_usd"
            except Exception as sample_exc:
                logging.getLogger("drn").warning("verified image usage sample read failed: %s", sample_exc)

            # No estimated image rates are injected. A verified sample must be
            # an exact successful API response cost matched to account credits.

        # Read the live Toman/credit conversion shown by KayaAI pricing page.
        # The page's budget estimator pairs a Toman budget with estimated credits.
        fx_rate = None
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as fx_client:
            pricing_response = await fx_client.get("https://kayaai.ir/pricing")
            pricing_response.raise_for_status()
            pricing_html = pricing_response.text
        pricing_text = _kaya_digits(unescape(re.sub(r"<[^>]+>", " ", pricing_html))).replace("٬", ",")
        # KayaAI's pricing calculator renders the selected budget and its
        # matching credit estimate together (currently 1,000,000 Toman ->
        # 2,187 credits). Never pair the budget with an unrelated "100 credits"
        # gift/footer text elsewhere on the page.
        paired = re.search(
            r"1\s*,\s*000\s*,\s*000\s*تومان.{0,180}?([0-9][0-9,]*)\s*اعتبار",
            pricing_text, flags=re.S
        )
        if paired:
            credits_value = float(paired.group(1).replace(",", ""))
            if credits_value > 0:
                candidate_rate = 1_000_000.0 / credits_value
                if 100.0 <= candidate_rate <= 2000.0:
                    fx_rate = candidate_rate
        if fx_rate is None:
            raise RuntimeError("KayaAI live credit conversion could not be verified; previous FX retained")

        # The site advertises all active model cards, but not every modality has
        # token input/output prices. Validate card coverage separately from the
        # subset eligible for token-rate pricing.
        minimum_cards = max(100, int(advertised_total * 0.95)) if advertised_total else 100
        if len(catalog_ids) < minimum_cards:
            raise RuntimeError(
                f"incomplete catalog: cards={len(catalog_ids)}, priced={len(parsed)}, "
                f"advertised={advertised_total}, successful_pages={len(seen_pages)}; "
                "old snapshot retained"
            )
        if not parsed:
            raise RuntimeError("catalog contained no parseable token prices; old snapshot retained")
        stamp = datetime.now(timezone.utc).isoformat()
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            # Remove historical all-catalog pricing rows: only the six approved
            # text models are eligible for token-rate billing in this product.
            placeholders = ",".join("?" for _ in KAYA_PRICING_TEXT_IDS)
            c.execute(f"DELETE FROM kaya_model_rates WHERE model NOT IN ({placeholders})", tuple(sorted(KAYA_PRICING_TEXT_IDS)))
            c.execute(f"DELETE FROM kaya_model_rates WHERE model IN ({placeholders})", tuple(sorted(KAYA_PRICING_TEXT_IDS)))
            image_placeholders = ",".join("?" for _ in KAYA_PRICING_IMAGE_IDS)
            c.execute(f"DELETE FROM kaya_image_model_rates WHERE model NOT IN ({image_placeholders})", tuple(sorted(KAYA_PRICING_IMAGE_IDS)))
            c.execute(f"DELETE FROM kaya_image_model_rates WHERE model IN ({image_placeholders})", tuple(sorted(KAYA_PRICING_IMAGE_IDS)))
            for model, raw_text in image_card_texts.items():
                c.execute(
                    "INSERT INTO kaya_image_model_rates(model,unit_price_toman,unit_price_credits,source,raw_card_text,synced_at) "
                    "VALUES(?,NULL,NULL,?,?,?)",
                    (model, "kayaai_models_card_unpriced", raw_text, stamp),
                )
            for model, (input_price, output_price) in parsed.items():
                c.execute(
                    "INSERT INTO kaya_model_rates(model,input_toman_m,output_toman_m,source,synced_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(model) DO UPDATE SET "
                    "input_toman_m=excluded.input_toman_m,output_toman_m=excluded.output_toman_m, "
                    "source=excluded.source,synced_at=excluded.synced_at",
                    (model, input_price, output_price, "kayaai_models", stamp),
                )
            # Image pricing is stored separately. Only explicit per-image
            # catalog rates, successful exact-model history charges, or
            # controlled inline-USD samples matched to account credit deltas
            # are stored. Unverified dashboard estimates are never accepted.
            for model, (price_toman, price_credits, raw_text) in image_parsed.items():
                c.execute(
                    "INSERT INTO kaya_image_model_rates(model,unit_price_toman,unit_price_credits,source,raw_card_text,synced_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(model) DO UPDATE SET "
                    "unit_price_toman=excluded.unit_price_toman,unit_price_credits=excluded.unit_price_credits, "
                    "source=excluded.source,raw_card_text=excluded.raw_card_text,synced_at=excluded.synced_at",
                    (model, price_toman, price_credits, image_price_sources.get(model, "kayaai_models_card_unpriced"), raw_text, stamp),
                )
            c.execute(
                "INSERT INTO kaya_credit_fx(id,toman_per_credit,synced_at,status,source) VALUES(1,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET toman_per_credit=excluded.toman_per_credit, "
                "synced_at=excluded.synced_at,status=excluded.status,source=excluded.source",
                (fx_rate, stamp, "ok", "https://kayaai.ir/pricing"),
            )
            missing_text = sorted(KAYA_PRICING_TEXT_IDS - set(parsed))
            missing_image = sorted(KAYA_PRICING_IMAGE_IDS - set(image_parsed))
            detail = (f"catalog pages={len(seen_pages)}; "
                      f"cards={len(catalog_ids)}; advertised={advertised_total or 'unknown'}; "
                      f"target_matches={len(target_catalog_ids)}/8; "
                      f"target_text_priced={len(parsed)}/8; target_image_cards={len(image_card_texts)}/3; "
                      f"target_image_catalog_or_usage_priced={len(image_parsed)}/3; "
                      f"image_usage_samples=" + ",".join(f"{k}:{v}" for k, v in sorted(image_usage_counts.items())) + "; "
                      f"verified_inline_image_samples=" + ",".join(f"{k}:{v:.6f}" for k, v in sorted(verified_inline_samples.items())) + "; "
                      f"missing_text={','.join(missing_text) or 'none'}; "
                      f"missing_image_catalog_price={','.join(missing_image) or 'none'}; "
                      f"other_catalog_cards_scanned={max(0, len(catalog_ids)-len(target_catalog_ids))}; "
                      f"toman_per_credit={fx_rate:.4f}")
            c.execute(
                "INSERT INTO kaya_price_sync(id,synced_at,model_count,status,detail) VALUES(1,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET synced_at=excluded.synced_at,model_count=excluded.model_count, "
                "status=excluded.status,detail=excluded.detail",
                (stamp, len(parsed) + len(image_parsed), "ok", detail),
            )
        logging.getLogger("drn").info(
            "KayaAI full catalog scan complete: %d/11 approved IDs matched; text prices=%d/8; image prices=%d/3; total priced=%d/11; cards=%d (%s)",
            len(target_catalog_ids), len(parsed), len(image_parsed), len(parsed) + len(image_parsed), len(catalog_ids), detail
        )
        return True, detail
    except Exception as exc:
        logging.getLogger("drn").warning("KayaAI price sync failed: %s", exc)
        try:
            with db() as c:
                c.execute(
                    "INSERT INTO kaya_price_sync(id,status,detail) VALUES(1,'error',?) "
                    "ON CONFLICT(id) DO UPDATE SET status='error',detail=excluded.detail",
                    (str(exc)[:500],),
                )
        except Exception:
            pass
        return False, str(exc)[:300]

async def maintenance_tick(app, state, now=None):
    now = time.time() if now is None else now
    if now - state.get("kaya_price_sync", -1e9) >= 3600:
        state["kaya_price_sync"] = now
        ok, detail = await sync_kaya_catalog()
        if not ok:
            await notify_admin(app, "همگام‌سازی ⚠️ تعرفه KayaAI انجام نشد؛ snapshot قبلی حفظ شد.\n" + detail)
    if now - state.get("backup", -1e9) >= 86400:
        state["backup"] = now
        age = newest_backup_age(now)
        if age is None or age >= 86400:
            path = await asyncio.to_thread(make_backup)
            if BACKUP_TO_TELEGRAM:
                await send_backup(app, path)
    if now - state.get("credits", -1e9) >= 900:
        state["credits"] = now
        bal = await kaya_account_balance()
        if bal is not None and bal < KAYA_LOW_CREDITS and now - state.get("credits_alert", -1e9) >= 21600:
            state["credits_alert"] = now
            await notify_admin(app, f"اعتبار ⚠️ KayaAI رو به اتمام است: {bal:.1f} اعتبار باقی مانده (حدود {int(bal // 40)} تصویر). لطفاً شارژ کن.")
    if now - state.get("pay", -1e9) >= 21600:
        state["pay"] = now
        with db() as c:
            n = c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='review'").fetchone()[0]
        if n:
            await notify_admin(app, f"💳 {n} پرداخت منتظر بررسی توست: /payments")
    if now - state.get("purge", -1e9) >= 86400:
        state["purge"] = now
        cutoff = (datetime.now(timezone.utc) - timedelta(days=PROMPT_KEEP_DAYS)).isoformat()
        with db() as c:
            c.execute("UPDATE horde_jobs SET prompt='' WHERE created_at<? AND prompt!=''", (cutoff,))
            c.execute("DELETE FROM free_usage WHERE day<?", (tehran_day(-3),))
            c.execute("DELETE FROM chat_history WHERE ts<?", (now - PROMPT_KEEP_DAYS * 86400,))
            exp_cutoff = (datetime.now(timezone.utc) - timedelta(hours=PAYMENT_EXPIRE_HOURS)).isoformat()
            c.execute("UPDATE payment_requests SET status='expired' WHERE status IN ('awaiting_payment','awaiting_reference') AND created_at<?", (exp_cutoff,))
            try:
                c.execute("PRAGMA wal_checkpoint(PASSIVE);")
            except sqlite3.OperationalError:
                pass

async def maintenance_loop(app):
    state = {}
    await asyncio.sleep(20)
    while True:
        try:
            await maintenance_tick(app, state)
        except Exception:
            logging.getLogger("drn").exception("maintenance failed")
        await asyncio.sleep(300)

async def post_init(app):
    # Admin-only Telegram runtime: keep billing maintenance and pricing sync,
    # but never start user-facing job delivery workers.
    try:
        ok, detail = await sync_kaya_catalog(force=True)
        logging.getLogger("drn").info("startup KayaAI price sync: ok=%s %s", ok, detail)
        if not ok:
            await notify_admin(app, "همگام‌سازی ⚠️ اولیه تعرفه KayaAI ناموفق بود؛ صدور فاکتور تا Sync معتبر مسدود می‌ماند.\n" + str(detail)[:400])
    except Exception:
        logging.getLogger("drn").exception("startup price sync failed")
    app.bot_data["maintenance_task"] = asyncio.create_task(maintenance_loop(app))
    if AUTO_GATEWAY_ENABLED:
        app.bot_data["verify_task"] = asyncio.create_task(auto_verify_loop(app))

async def post_shutdown(app):
    for name in ("verify_task", "delivery_task"):
        if app.bot_data.get(name):
            app.bot_data[name].cancel()
    task = app.bot_data.get("maintenance_task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _health_report_html(lang="fa") -> str:
    with db() as c:
        pending_rev = c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='review'").fetchone()[0]
        awaiting_pay = c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='awaiting_payment'").fetchone()[0]
        neg_wallets = c.execute("SELECT COUNT(*) FROM wallets WHERE balance_tenths < 0").fetchone()[0]
        ps = c.execute("SELECT status, synced_at, model_count FROM kaya_price_sync WHERE id=1").fetchone()
        text_rates_n = c.execute("SELECT COUNT(*) FROM kaya_model_rates").fetchone()[0]
        image_rates_n = c.execute("SELECT COUNT(*) FROM kaya_image_model_rates WHERE unit_price_toman>0 OR unit_price_credits>0").fetchone()[0]
        rates_n = text_rates_n + image_rates_n
    if ps:
        price_sync_line = f"{ps[0]} @ {ps[1] or '?'} ({ps[2] or rates_n} models; text={text_rates_n}, image={image_rates_n})"
    else:
        price_sync_line = f"never (bootstrap only; text={text_rates_n}, image={image_rates_n})"
    gw_state = "ON" if AUTO_GATEWAY_ENABLED else "OFF"
    sb_state = "SANDBOX" if ZARINPAL_SANDBOX else "LIVE"
    return (
        f"🩺 <b>Drn AI Health (v{BOT_VERSION})</b>\n"
        f"• DB: <code>{html_escape(DB_PATH)}</code> (WAL)\n"
        f"• Gateway: <b>{gw_state}</b> ({AUTO_GATEWAY_PROVIDER} / {sb_state})\n"
        f"• Payments: review={pending_rev}, awaiting={awaiting_pay}\n"
        f"• Negative wallets: <b>{neg_wallets}</b>\n"
        f"• Backups: age={int(newest_backup_age() or 0)}s\n"
        f"• Kaya price sync: {html_escape(price_sync_line)}\n"
        f"• Profit rule: {PROFIT_PERCENT:.0f}% {PROFIT_MODE}"
    )

async def _run_syncprices(lang="fa"):
    """Force KayaAI catalog price sync; return HTML status message."""
    ok, detail = await sync_kaya_catalog(force=True)
    with db() as c:
        text_n = c.execute("SELECT COUNT(*) FROM kaya_model_rates").fetchone()[0]
        image_n = c.execute("SELECT COUNT(*) FROM kaya_image_model_rates WHERE unit_price_toman>0 OR unit_price_credits>0").fetchone()[0]
        n = text_n + image_n
        fx = c.execute("SELECT toman_per_credit, status FROM kaya_credit_fx WHERE id=1").fetchone()
    fx_txt = f"{float(fx[0]):.2f}" if fx and fx[1] == "ok" else "n/a"
    if ok:
        if lang == "en":
            return (
                f"✅ Sync OK (v{BOT_VERSION})\n"
                f"Priced models: <b>{n}</b> (text {text_n}/8, image {image_n}/3)\n"
                f"Toman/credit: <b>{fx_txt}</b>\n"
                f"Profit: <b>{PROFIT_PERCENT:.0f}%</b> ({PROFIT_MODE})\n"
                f"<code>{html_escape(str(detail)[:400])}</code>"
            )
        return (
            f"✅ همگام‌سازی موفق (v{BOT_VERSION})\n"
            f"مدل‌های قیمت‌گذاری‌شده: <b>{n}</b> (متنی {text_n}/8، تصویری {image_n}/3)\n"
            f"نرخ تومان/اعتبار: <b>{fx_txt}</b>\n"
            f"حاشیه سود: <b>{PROFIT_PERCENT:.0f}%</b> ({PROFIT_MODE})\n"
            f"<code>{html_escape(str(detail)[:400])}</code>"
        )
    if lang == "en":
        return f"❌ Sync failed:\n<code>{html_escape(str(detail)[:500])}</code>"
    return f"❌ همگام‌سازی ناموفق:\n<code>{html_escape(str(detail)[:500])}</code>"



async def probeimagecost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only, explicitly confirmed live probe to discover an exact image cost."""
    lang = get_user_lang(update.effective_user.id, context)
    args = list(context.args or [])
    if len(args) != 2 or args[1].upper() != "CONFIRM":
        await update.effective_message.reply_text(
            "این دستور یک تصویر واقعی تولید می‌کند و از اعتبار KayaAI هزینه می‌گیرد.\n"
            "برای تأیید اجرا: /probeimagecost openai/gpt-5.4-image-2 CONFIRM"
            if lang != "en" else
            "This command generates a real image and consumes KayaAI credits.\n"
            "To confirm: /probeimagecost openai/gpt-5.4-image-2 CONFIRM"
        )
        return
    model = args[0].strip()
    if model not in KAYA_PRICING_IMAGE_IDS:
        await update.effective_message.reply_text(
            "شناسه مدل در فهرست مجاز قیمت‌گذاری تصویر نیست."
            if lang != "en" else "Model ID is not in the approved image-pricing list."
        )
        return
    if not KAYA_API_KEY:
        await update.effective_message.reply_text("KAYA_API_KEY تنظیم نشده است.")
        return

    status = await update.effective_message.reply_text(
        f"آزمایش واقعی {model} شروع شد؛ ممکن است از اعتبار KayaAI هزینه کسر شود..."
        if lang != "en" else
        f"Live probe for {model} started; KayaAI credits may be consumed..."
    )
    try:
        async with kaya_lock(model):
            started_at = datetime.now(timezone.utc)
            before_total = await kaya_account_total_used()
            _image_data, usage = await kaya_image_generate(
                "A simple centered geometric still-life on a clean neutral background.",
                model, allow_nsfw=False
            )
            after_total = await kaya_account_total_used()
            charge, source, note, credits, cost_toman, request_id = await resolve_kaya_image_charge(
                int(update.effective_user.id), model, usage,
                before_total=before_total, after_total=after_total,
                started_at=started_at
            )
        if charge is None:
            result = (
                f"هزینه واقعی هنوز قابل تأیید نشد؛ هیچ قیمت تخمینی ثبت نشد.\n"
                f"مدل: {model}\nشناسه پاسخ: {request_id or 'ناموجود'}\n{note}"
                if lang != "en" else
                f"Actual cost could not be verified; no estimated price was stored.\n"
                f"Model: {model}\nResponse ID: {request_id or 'unavailable'}\n{note}"
            )
        else:
            sync_ok, sync_detail = await sync_kaya_catalog(force=True)
            result = (
                f"هزینه واقعی ثبت شد.\nمدل: {model}\nهزینه: {credits:.6f} اعتبار KayaAI"
                f"\nهزینه تأمین‌کننده: {cost_toman:,.2f} تومان\nمنبع: {source}"
                f"\nهمگام‌سازی قیمت: {'موفق' if sync_ok else 'ناموفق'}\n{sync_detail}\n{note}"
                if lang != "en" else
                f"Actual cost captured.\nModel: {model}\nCost: {credits:.6f} KayaAI credits"
                f"\nProvider cost: {cost_toman:,.2f} Toman\nSource: {source}"
                f"\nPrice sync: {'OK' if sync_ok else 'failed'}\n{sync_detail}\n{note}"
            )
        await status.edit_text(result[:3900])
    except Exception as exc:
        await status.edit_text(
            ("آزمایش ناموفق بود: " if lang != "en" else "Probe failed: ") + str(exc)[:3500]
        )


async def syncprices_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: force refresh of KayaAI catalog prices from the public website."""
    uid = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(uid, context)
    if uid != ADMIN_ID:
        await update.effective_message.reply_text(t(lang, "admin_denied"))
        return
    await update.effective_message.reply_text(
        "در حال ⏳ همگام‌سازی تعرفه مدل‌های پولی از سایت KayaAI..." if lang != "en"
        else "⏳ Syncing paid model prices from KayaAI..."
    )
    msg = await _run_syncprices(lang=lang)
    await update.effective_message.reply_text(msg, parse_mode="HTML")

async def health_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else 0
    lang = get_user_lang(uid, context)
    if uid != ADMIN_ID:
        await update.effective_message.reply_text(t(lang, "admin_denied"))
        return
    await update.effective_message.reply_text(_health_report_html(lang=lang), parse_mode="HTML")

def main():
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN در فایل .env تنظیم نشده است.")
    init_db()
    init_lang_db()
    init_admin_db()
    recovered = recover_wallet_holds()
    if recovered:
        logging.getLogger("drn").warning("returned %s unfinished wallet reservations", recovered)
    from telegram.request import HTTPXRequest
    _req = HTTPXRequest(connect_timeout=20.0, read_timeout=35.0, write_timeout=35.0, pool_timeout=20.0)
    _bot = DiscreetBot(token=BOT_TOKEN, request=_req)
    builder = Application.builder().bot(_bot).post_init(post_init).post_shutdown(post_shutdown)
    if os.getenv("CONCURRENT_UPDATES", "1").strip() != "0":
        builder = builder.concurrent_updates(True)
    app = builder.build()
    app.add_error_handler(on_error)
    # Telegram remains the identity bootstrap channel for the standalone app.
    # All other public chat/media handlers stay disabled in the admin bot.
    app.add_handler(CommandHandler("app_pair", app_pair_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("admin", admin_panel, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("help_admin", admin_session_required(help_admin_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("backup", admin_session_required(backup_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("health", admin_session_required(health_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("syncprices", admin_session_required(syncprices_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("probeimagecost", admin_session_required(probeimagecost_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("billing_pending", admin_session_required(billing_pending_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("billing_reconcile", admin_session_required(billing_reconcile_command), filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^(admin_login|admin(?::|$)|payment:(approve|reject):)"))
    # Password and other text-based admin prompts are accepted only from ADMIN_ID.
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & filters.User(user_id=ADMIN_ID),
        handle_text,
    ))
    print(f"Drn AI v{BOT_VERSION} started...")
    app.run_polling()

if __name__ == "__main__":
    main()

