import os
import hashlib
import secrets
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import bot

app = FastAPI(title="Drn AI Local API", version="0.1.0")
# Native Android client calls loopback only. No wildcard network exposure is needed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost", "http://127.0.0.1"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

bot.init_db()
bot.init_lang_db()
bot.init_admin_db()

def utcnow():
    return datetime.now(timezone.utc)

def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

class PairRequest(BaseModel):
    code: str = Field(min_length=8, max_length=8, pattern=r"^\d{8}$")

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)

async def current_user(authorization: Optional[str] = Header(default=None)) -> int:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "ابتدا اپلیکیشن را با ربات تلگرام متصل کنید.")
    token = authorization[7:].strip()
    if len(token) < 30:
        raise HTTPException(401, "نشست نامعتبر است.")
    token_hash = digest(token)
    now = utcnow().isoformat()
    with bot.db() as c:
        row = c.execute("SELECT user_id FROM app_sessions WHERE token_hash=?", (token_hash,)).fetchone()
        if not row:
            raise HTTPException(401, "نشست منقضی یا نامعتبر است؛ دوباره اتصال را انجام دهید.")
        c.execute("UPDATE app_sessions SET last_used_at=? WHERE token_hash=?", (now, token_hash))
    return int(row["user_id"])

@app.get("/health")
async def health():
    return {"ok": True, "service": "Drn AI Local API", "version": "0.1.0", "bot_version": bot.BOT_VERSION}

@app.post("/v1/auth/pair")
async def pair(req: PairRequest):
    now = utcnow()
    code_hash = digest(req.code)
    token = secrets.token_urlsafe(40)
    token_hash = digest(token)
    with bot.db() as c:
        row = c.execute(
            "SELECT user_id, expires_at FROM app_pair_codes WHERE code_hash=?",
            (code_hash,)
        ).fetchone()
        if not row:
            raise HTTPException(400, "کد اتصال اشتباه است یا قبلاً استفاده شده.")
        try:
            expires = datetime.fromisoformat(row["expires_at"])
        except Exception:
            expires = now - timedelta(seconds=1)
        if expires < now:
            c.execute("DELETE FROM app_pair_codes WHERE code_hash=?", (code_hash,))
            raise HTTPException(400, "مهلت کد اتصال تمام شده است. در تلگرام /app_pair را دوباره بزنید.")
        uid = int(row["user_id"])
        c.execute("DELETE FROM app_pair_codes WHERE code_hash=?", (code_hash,))
        c.execute(
            "INSERT INTO app_sessions(token_hash,user_id,created_at,last_used_at) VALUES(?,?,?,?)",
            (token_hash, uid, now.isoformat(), now.isoformat())
        )
    return {"access_token": token, "token_type": "bearer", "user_id": uid}

@app.get("/v1/me")
async def me(uid: int = Depends(current_user)):
    lang = bot.get_user_lang(uid)
    w = bot.wallet_balance(uid)
    return {
        "user_id": uid,
        "language": lang,
        "wallet_tokens": round(w["balance_tenths"] / 10, 1),
        "bot_version": bot.BOT_VERSION,
        "app_api_version": "0.1.0",
    }

@app.get("/v1/wallet")
async def wallet(uid: int = Depends(current_user)):
    lang = bot.get_user_lang(uid)
    w = bot.wallet_balance(uid)
    history = bot.wallet_history_lines(uid, limit=10, lang=lang)
    return {
        "language": lang,
        "balance": round(w["balance_tenths"] / 10, 1),
        "purchased": round(w["purchased_tenths"] / 10, 1),
        "spent": round(w["spent_tenths"] / 10, 1),
        "vip_text_messages": int(w["text_messages"]),
        "vip_images": int(w["image_count"]),
        "price_per_token_rial": int(bot.TOKEN_PRICE_RIAL),
        "history": history,
        "packages": [50, 100, 250, 500, 1000],
    }

@app.post("/v1/wallet/invoice/{tokens}")
async def create_invoice(tokens: int, uid: int = Depends(current_user)):
    if tokens not in (50, 100, 250, 500, 1000):
        raise HTTPException(400, "بسته توکن نامعتبر است.")
    request_id, amount = bot.wallet_create_payment(uid, tokens)
    pay_url, gateway_error = await bot.gateway_create_payment(
        request_id, amount, f"شارژ کیف پول Drn AI - {tokens} توکن"
    )
    return {
        "invoice_id": request_id,
        "tokens": tokens,
        "amount_rial": amount,
        "payment_url": pay_url,
        "bank_details": bot.BANK_DETAILS,
        "gateway_error": gateway_error,
        "status": "awaiting_payment",
    }

@app.post("/v1/wallet/invoice/{invoice_id}/verify")
async def verify_invoice(invoice_id: int, uid: int = Depends(current_user)):
    with bot.db() as c:
        req = c.execute(
            "SELECT * FROM payment_requests WHERE id=? AND user_id=?",
            (invoice_id, uid)
        ).fetchone()
    if not req:
        raise HTTPException(404, "فاکتور پیدا نشد.")
    if req["status"] == "approved":
        return {"ok": True, "status": "approved", "tokens": int(req["tokens"])}
    if req["status"] in ("expired", "cancelled", "rejected"):
        return {"ok": False, "status": req["status"]}
    ok, ref_id, err = await bot.gateway_verify_payment(
        invoice_id, (req["reference"] or "").strip(), int(req["amount_rial"])
    )
    if not ok:
        return {"ok": False, "status": req["status"], "message": str(err)[:300]}
    now_iso = utcnow().isoformat()
    with bot.db() as c:
        cur = c.execute(
            "UPDATE payment_requests SET status='approved', reference=?, reviewed_at=? "
            "WHERE id=? AND user_id=? AND status!='approved'",
            (f"ZP:{ref_id}", now_iso, invoice_id, uid)
        )
        if cur.rowcount == 1:
            tenths = int(req["tokens"]) * 10
            c.execute("INSERT OR IGNORE INTO wallets(user_id) VALUES(?)", (uid,))
            c.execute(
                "UPDATE wallets SET balance_tenths=balance_tenths+?, purchased_tenths=purchased_tenths+? WHERE user_id=?",
                (tenths, tenths, uid)
            )
            c.execute(
                "INSERT INTO wallet_transactions(user_id,delta_tenths,kind,description,created_at) VALUES(?,?,?,?,?)",
                (uid, tenths, "purchase", f"پرداخت خودکار اپلیکیشن #{invoice_id} (Ref:{ref_id})", now_iso)
            )
    bot.grant_referral_on_first_approval(uid)
    return {"ok": True, "status": "approved", "tokens": int(req["tokens"]), "reference": str(ref_id)}

@app.get("/v1/models")
async def models(uid: int = Depends(current_user)):
    provider = bot.selected_provider(uid)
    model = bot.selected_model(uid, provider)
    return {
        "provider": provider,
        "model_id": model,
        "model_label": bot.short_model_name(model),
        "tier": "paid" if provider == "kaya" else "free",
        "note": "در این مرحله انتخاب مدل از تنظیمات فعلی ربات تلگرام خوانده می‌شود."
    }

_chat_locks = {}
_last_request = {}

@app.post("/v1/chat")
async def chat(req: ChatRequest, uid: int = Depends(current_user)):
    prompt = req.message.strip()
    if not prompt:
        raise HTTPException(400, "پیام خالی است.")
    provider = bot.selected_provider(uid)
    model = bot.selected_model(uid, provider)
    lang = bot.get_user_lang(uid)

    # Do not bypass the existing KayaAI wallet reservation/settlement logic.
    # Until the Telegram and local API share one billing lock, VIP chat is intentionally
    # disabled in the local app to prevent concurrent billing races across processes.
    if provider == "kaya":
        raise HTTPException(
            409,
            "گفت‌وگوی VIP در اپلیکیشن هنوز فعال نشده؛ برای جلوگیری از تداخل تسویه کیف پول، فعلاً از ربات تلگرام استفاده کنید."
        )

    now = asyncio.get_running_loop().time()
    if now - _last_request.get(uid, 0) < 2.0:
        raise HTTPException(429, "برای ارسال پیام بعدی کمی صبر کنید.")
    if bot.free_daily_left(uid, "text") <= 0 and uid != bot.ADMIN_ID:
        raise HTTPException(429, "سهمیه رایگان امروز تمام شده است.")

    lock = _chat_locks.setdefault(uid, asyncio.Lock())
    async with lock:
        with bot.db() as c:
            rows = c.execute(
                "SELECT role,content FROM app_chat_messages WHERE user_id=? ORDER BY id DESC LIMIT 12",
                (uid,)
            ).fetchall()
        history = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
        history.append({"role": "user", "content": prompt})
        bot.trim_history(history)
        messages = bot.with_system_prompt(history, lang=lang)
        _last_request[uid] = asyncio.get_running_loop().time()
        try:
            answer, usage, used_model, headers, used_provider = await bot.chat_with_failover(
                provider, messages, model, uid, None, True
            )
            now_iso = utcnow().isoformat()
            with bot.db() as c:
                c.execute(
                    "INSERT INTO app_chat_messages(user_id,role,content,created_at) VALUES(?,?,?,?)",
                    (uid, "user", prompt, now_iso)
                )
                c.execute(
                    "INSERT INTO app_chat_messages(user_id,role,content,created_at) VALUES(?,?,?,?)",
                    (uid, "assistant", answer, now_iso)
                )
                c.execute(
                    "DELETE FROM app_chat_messages WHERE user_id=? AND id NOT IN "
                    "(SELECT id FROM app_chat_messages WHERE user_id=? ORDER BY id DESC LIMIT 40)",
                    (uid, uid)
                )
            bot.record_usage(uid, used_provider, used_model, "text", usage, "ok", detail="Android local app")
            bot.free_usage_add(uid, "text")
            return {
                "answer": answer,
                "model": bot.short_model_name(used_model),
                "provider": used_provider,
                "remaining_free": max(0, bot.free_daily_left(uid, "text")),
            }
        except Exception as exc:
            bot.record_usage(uid, provider, model, "text", status="error", detail=f"Android app: {exc}")
            raise HTTPException(502, str(exc)[:1200])

@app.get("/v1/history")
async def history(uid: int = Depends(current_user)):
    with bot.db() as c:
        rows = c.execute(
            "SELECT role,content,created_at FROM app_chat_messages WHERE user_id=? ORDER BY id DESC LIMIT 40",
            (uid,)
        ).fetchall()
    return {"messages": [
        {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
        for r in reversed(rows)
    ]}

@app.delete("/v1/history")
async def clear_history(uid: int = Depends(current_user)):
    with bot.db() as c:
        c.execute("DELETE FROM app_chat_messages WHERE user_id=?", (uid,))
    return {"ok": True}

@app.get("/v1/support")
async def support(uid: int = Depends(current_user)):
    lang = bot.get_user_lang(uid)
    return {
        "title": "Support" if lang == "en" else "پشتیبانی",
        "telegram": "https://t.me/Drnqx",
        "message": (
            "For bug reports, contact @Drnqx and include the screen, steps, and error."
            if lang == "en" else
            "برای گزارش مشکل، از طریق @Drnqx پیام بده و نام بخش، مراحل رخداد و تصویر خطا را ارسال کن."
        )
    }
