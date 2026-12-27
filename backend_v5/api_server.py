from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import sys
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from code_runner import run_python

LOG = logging.getLogger("drn.api")
ROOT = Path(__file__).resolve().parent
ENV_FILE = os.getenv("DRN_ENV_FILE")
if ENV_FILE:
    load_dotenv(ENV_FILE, override=False)
else:
    load_dotenv(override=False)

# The Telegram bot and this API import the exact same module and DB path.
PROJECT_ROOT = ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from android_backend import shared_core as core

# Resolve DB_PATH before the core's first DB access. run.py sets this to the
# existing Telegram bot database; no second billing database is permitted.
data_dir = Path(os.getenv("DRN_DATA_DIR", os.getcwd())).expanduser()
db_value = os.getenv("DB_PATH", "bot_usage.sqlite3")
db_path = Path(db_value).expanduser()
if not db_path.is_absolute():
    db_path = data_dir / db_path
if not db_path.is_file():
    raise RuntimeError(f"Existing Drn AI database not found: {db_path}")
core.DB_PATH = str(db_path.resolve())
os.environ["DB_PATH"] = core.DB_PATH

app = FastAPI(
    title="Drn AI API",
    version="5.3.4",
    description="Backend API for Drn AI Android 4.2.9. Uses the shared Drn AI 4.1.39 Core.",
)
origins = [x.strip() for x in os.getenv("DRN_CORS_ORIGINS", "").split(",") if x.strip()]
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def db():
    return core.db()

def ensure_column(conn, table: str, column: str, definition: str):
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

def init_api_schema():
    core.init_db()
    try:
        core.init_lang_db()
    except Exception:
        LOG.exception("language schema init failed")
    try:
        core.init_admin_db()
    except Exception:
        LOG.exception("admin schema init failed")
    with db() as c:
        ensure_column(c, "app_sessions", "expires_at", "TEXT")
        ensure_column(c, "app_sessions", "device_name", "TEXT DEFAULT ''")
        ensure_column(c, "app_sessions", "session_id", "TEXT")
        ensure_column(c, "app_sessions", "last_ip", "TEXT DEFAULT ''")
        c.execute("""CREATE TABLE IF NOT EXISTS app_auth_identities (
            provider TEXT NOT NULL,
            subject TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            email TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            password_hash TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            last_login_at TEXT NOT NULL,
            PRIMARY KEY(provider, subject)
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_auth_user ON app_auth_identities(user_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_auth_email ON app_auth_identities(email)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_auth_phone ON app_auth_identities(phone)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_auth_otps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            destination TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            consumed_at TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_otp_dest ON app_auth_otps(channel,destination,created_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_conversations (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL DEFAULT 'گفت‌وگوی جدید',
            model_id TEXT NOT NULL DEFAULT '',
            project_id TEXT DEFAULT '',
            gpt_id TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0
        )""")
        # Migrate databases created by older Drn AI builds. CREATE TABLE IF NOT EXISTS
        # does not add columns to an existing table, so keep the existing rows and
        # add only missing fields required by the app API.
        ensure_column(c, "app_conversations", "title", "TEXT NOT NULL DEFAULT 'گفت‌وگوی جدید'")
        ensure_column(c, "app_conversations", "model_id", "TEXT NOT NULL DEFAULT ''")
        ensure_column(c, "app_conversations", "project_id", "TEXT DEFAULT ''")
        ensure_column(c, "app_conversations", "gpt_id", "TEXT DEFAULT ''")
        ensure_column(c, "app_conversations", "created_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(c, "app_conversations", "updated_at", "TEXT NOT NULL DEFAULT ''")
        ensure_column(c, "app_conversations", "archived", "INTEGER NOT NULL DEFAULT 0")

        # Older bot databases may have app_conversations.id declared as
        # INTEGER PRIMARY KEY. The app API creates UUID text IDs, which causes
        # SQLite "datatype mismatch" unless the legacy table is rebuilt.
        conv_info = c.execute("PRAGMA table_info(app_conversations)").fetchall()
        conv_id_col = next((row for row in conv_info if row[1] == "id"), None)
        if conv_id_col and str(conv_id_col[2] or "").upper() != "TEXT":
            c.execute("DROP INDEX IF EXISTS idx_app_conv_user")
            c.execute("""CREATE TABLE app_conversations_new (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT 'گفت‌وگوی جدید',
                model_id TEXT NOT NULL DEFAULT '',
                project_id TEXT DEFAULT '',
                gpt_id TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0
            )""")
            c.execute("""INSERT INTO app_conversations_new
                (id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at,archived)
                SELECT CAST(id AS TEXT),user_id,COALESCE(title,'گفت‌وگوی جدید'),
                       COALESCE(model_id,''),COALESCE(project_id,''),COALESCE(gpt_id,''),
                       COALESCE(created_at,''),COALESCE(updated_at,''),COALESCE(archived,0)
                FROM app_conversations""")
            c.execute("DROP TABLE app_conversations")
            c.execute("ALTER TABLE app_conversations_new RENAME TO app_conversations")
            LOG.warning("Migrated app_conversations.id from %s to TEXT; existing conversations preserved",
                        conv_id_col[2])
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_conv_user ON app_conversations(user_id,updated_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_conversation_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            model_id TEXT DEFAULT '',
            attachments_json TEXT DEFAULT '[]',
            sources_json TEXT DEFAULT '[]',
            created_at TEXT NOT NULL
        )""")
        ensure_column(c, "app_conversation_messages", "model_id", "TEXT DEFAULT ''")
        ensure_column(c, "app_conversation_messages", "attachments_json", "TEXT DEFAULT '[]'")
        ensure_column(c, "app_conversation_messages", "sources_json", "TEXT DEFAULT '[]'")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_messages_conv ON app_conversation_messages(conversation_id,id)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_message_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            conversation_id TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            rating TEXT NOT NULL CHECK(rating IN ('up','down')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id,conversation_id,message_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_projects (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            instructions TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_projects_user ON app_projects(user_id,updated_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_custom_gpts (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            instructions TEXT NOT NULL,
            model_id TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_gpts_user ON app_custom_gpts(user_id,updated_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_memories (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            source TEXT DEFAULT 'user',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_memory_user ON app_memories(user_id,active)")
        c.execute("""CREATE TABLE IF NOT EXISTS app_user_settings (
            user_id INTEGER NOT NULL,
            setting_key TEXT NOT NULL,
            setting_value TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(user_id,setting_key)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_daily_feature_usage (
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            feature TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id,day,feature)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_rate_limits (
            user_id INTEGER NOT NULL,
            feature TEXT NOT NULL,
            last_at REAL NOT NULL,
            PRIMARY KEY(user_id,feature)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_account_merges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_user_id INTEGER NOT NULL,
            target_user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT ''
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_support_tickets (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            subject TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_image_jobs (
            job_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            conversation_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'processing',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS app_library_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            category TEXT NOT NULL, filename TEXT NOT NULL DEFAULT '',
            mime TEXT NOT NULL DEFAULT 'application/octet-stream', size INTEGER NOT NULL DEFAULT 0,
            content_data TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '',
            conversation_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_library_user_created ON app_library_items(user_id,created_at DESC)")
        # Existing sessions created by the original 4.1.33 pairing flow remain valid.
        c.execute("UPDATE app_sessions SET session_id=lower(hex(randomblob(16))) WHERE session_id IS NULL OR session_id=''")
        c.execute("UPDATE app_sessions SET expires_at=? WHERE expires_at IS NULL OR expires_at=''",
                  ((datetime.now(timezone.utc)+timedelta(days=30)).isoformat(),))

CATALOG_SYNC_INTERVAL_SECONDS = max(
    900, int(os.getenv("DRN_CATALOG_SYNC_INTERVAL_SECONDS", "3600"))
)


async def _catalog_sync_loop():
    while True:
        await asyncio.sleep(CATALOG_SYNC_INTERVAL_SECONDS)
        try:
            ok, detail = await core.sync_kaya_catalog()
            if ok:
                LOG.info("KayaAI catalog refresh completed: %s", detail)
            else:
                LOG.warning("KayaAI catalog refresh failed; previous DB snapshot retained: %s", detail)
        except Exception:
            LOG.exception("KayaAI catalog refresh crashed; previous DB snapshot retained")


def save_library_item(user_id: int, category: str, filename: str, mime: str,
                      content_data: str, size: int, model_id: str = "", conversation_id: str = ""):
    if not content_data:
        return
    with db() as c:
        c.execute("""INSERT INTO app_library_items
            (user_id,category,filename,mime,size,content_data,model_id,conversation_id,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (int(user_id),str(category),str(filename or "file"),str(mime or "application/octet-stream"),
             max(0,int(size)),str(content_data),str(model_id or ""),str(conversation_id or ""),now_iso()))


@app.on_event("startup")
async def startup():
    init_api_schema()
    # Refresh the existing pricing tables before accepting normal app traffic.
    # sync_kaya_catalog() skips a successful snapshot younger than 30 minutes.
    try:
        ok, detail = await core.sync_kaya_catalog()
        if ok:
            LOG.info("Initial KayaAI catalog refresh: %s", detail)
        else:
            LOG.warning("Initial KayaAI catalog refresh failed; previous DB snapshot retained: %s", detail)
    except Exception:
        LOG.exception("Initial KayaAI catalog refresh crashed; previous DB snapshot retained")
    app.state.catalog_sync_task = asyncio.create_task(_catalog_sync_loop())
    LOG.info(
        "Drn AI API v5.3.4 ready (Core %s); DB=%s; KayaAI catalog refresh every %ss",
        getattr(core, "BOT_VERSION", "unknown"), core.DB_PATH, CATALOG_SYNC_INTERVAL_SECONDS
    )


@app.on_event("shutdown")
async def shutdown():
    task = getattr(app.state, "catalog_sync_task", None)
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

# ---- Context-aware bridge to the existing billing and model pipeline ----

_selection = contextvars.ContextVar("drn_selection", default=None)
_bridge = contextvars.ContextVar("drn_bridge", default=None)
_capture = contextvars.ContextVar("drn_capture", default=None)
_upload_bytes = contextvars.ContextVar("drn_upload_bytes", default=None)
_system_context = contextvars.ContextVar("drn_system_context", default="")
_search_user_id = contextvars.ContextVar("drn_search_user_id", default=None)

_original_selected_provider = core.selected_provider
_original_selected_model = core.selected_model
_original_selected_image_provider = core.selected_image_provider
_original_selected_image_model = core.selected_image_model
_original_get_history = core.get_history
_original_save_history = core.save_history
_original_clear_history = core.clear_history
_original_with_system_prompt = core.with_system_prompt
_original_send_long_reply = core.send_long_reply
_original_paid_search = core.perform_paid_web_search
_original_free_cooldown = core.free_cooldown_left

def selected_provider(user_id):
    selection = _selection.get()
    if selection and int(selection["user_id"]) == int(user_id):
        return selection["provider"]
    return _original_selected_provider(user_id)

def selected_model(user_id, provider):
    selection = _selection.get()
    if selection and int(selection["user_id"]) == int(user_id) and selection["provider"] == provider:
        return selection["model"]
    return _original_selected_model(user_id, provider)

def selected_image_provider(user_id):
    selection = _selection.get()
    if selection and int(selection["user_id"]) == int(user_id) and selection.get("image_provider"):
        return selection["image_provider"]
    return _original_selected_image_provider(user_id)

def selected_image_model(user_id):
    selection = _selection.get()
    if selection and int(selection["user_id"]) == int(user_id) and selection.get("image_model"):
        return selection["image_model"]
    return _original_selected_image_model(user_id)

def subscription_memory_window(plan: str) -> int:
    """Maximum retained conversation messages by subscription tier."""
    return {"free": 6, "go": 10, "plus": 14, "pro": 18, "max": 24}.get(
        str(plan or "free").lower(), 6
    )

def get_history(context, user_id, provider):
    bridge = _bridge.get() or {}
    conv_id = bridge.get("conversation_id")
    if not conv_id:
        return _original_get_history(context, user_id, provider)
    cache = context.user_data.setdefault("history", {})
    key = f"app:{conv_id}"
    if key not in cache:
        with db() as c:
            memory_window = subscription_memory_window(core.current_subscription_plan(int(user_id)))
            rows = c.execute(
                "SELECT role,content FROM app_conversation_messages WHERE conversation_id=? AND user_id=? ORDER BY id DESC LIMIT ?",
                (conv_id, int(user_id), memory_window),
            ).fetchall()
        cache[key] = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
        core.trim_history(cache[key])
    return cache[key]

def save_history(user_id, provider, prompt, answer):
    bridge = _bridge.get() or {}
    conv_id = bridge.get("conversation_id")
    if not conv_id:
        return _original_save_history(user_id, provider, prompt, answer)
    stamp = now_iso()
    model_id = str((bridge.get("selection") or {}).get("model") or "")
    with db() as c:
        owned = c.execute("SELECT id,title FROM app_conversations WHERE id=? AND user_id=?",
                          (conv_id, int(user_id))).fetchone()
        if not owned:
            return
        c.execute("""INSERT INTO app_conversation_messages
            (conversation_id,user_id,role,content,model_id,created_at)
            VALUES(?,?, 'user', ?, ?, ?)""", (conv_id,int(user_id),str(prompt),model_id,stamp))
        c.execute("""INSERT INTO app_conversation_messages
            (conversation_id,user_id,role,content,model_id,created_at)
            VALUES(?,?, 'assistant', ?, ?, ?)""", (conv_id,int(user_id),str(answer),model_id,stamp))
        title = str(owned["title"] or "")
        if title in ("", "گفت‌وگوی جدید", "New chat"):
            clean = str(prompt).strip().replace("\n"," ")
            title = clean[:56] + ("…" if len(clean)>56 else "")
        c.execute("UPDATE app_conversations SET title=?,model_id=?,updated_at=? WHERE id=? AND user_id=?",
                  (title,model_id,stamp,conv_id,int(user_id)))

def clear_history(context, user_id):
    bridge = _bridge.get() or {}
    conv_id = bridge.get("conversation_id")
    if conv_id:
        with db() as c:
            c.execute("DELETE FROM app_conversation_messages WHERE conversation_id=? AND user_id=?",
                      (conv_id,int(user_id)))
        context.user_data["history"] = {}
    else:
        _original_clear_history(context,user_id)

def with_system_prompt(history, lang="fa"):
    messages = _original_with_system_prompt(history, lang=lang)
    extra = _system_context.get()
    if extra and messages:
        messages[0]["content"] = str(messages[0].get("content","")) + "\n\n" + extra
    return messages

async def send_long_reply(message, text, tail="", lang=None, tail_html=""):
    capture = _capture.get()
    if capture is not None:
        capture["answer"] = str(text or "")
        capture["tail"] = str(tail or "")
        capture["sources_html"] = str(tail_html or "")
        return
    return await _original_send_long_reply(message,text,tail=tail,lang=lang,tail_html=tail_html)

async def _perform_bing_web_search(query, max_results=4):
    """Best-effort public Bing HTML search for PRO/MAX."""
    q = str(query or "").strip()[:300]
    if not q:
        return []
    try:
        async with httpx.AsyncClient(timeout=core.PAID_WEB_SEARCH_TIMEOUT, follow_redirects=True) as client:
            response = await client.get("https://www.bing.com/search", params={"q": q},
                headers={"User-Agent": "Mozilla/5.0 (compatible; DrnAI-WebSearch/1.0)", "Accept": "text/html"})
            response.raise_for_status()
        blocks = re.findall(r'<li class="b_algo".*?<h2><a[^>]+href="([^"]+)"[^>]*>(.*?)</a></h2>(.*?)</li>',
                            response.text, flags=re.I | re.S)
        results = []
        for url, title_html, body_html in blocks:
            title = re.sub(r"<[^>]+>", " ", title_html)
            snippet_match = re.search(r"<p[^>]*>(.*?)</p>", body_html, flags=re.I | re.S)
            snippet = re.sub(r"<[^>]+>", " ", snippet_match.group(1)) if snippet_match else ""
            title = re.sub(r"\s+", " ", title).strip()
            snippet = re.sub(r"\s+", " ", snippet).strip()
            if url.startswith("http") and title:
                results.append({"title": title[:160], "url": url, "snippet": snippet[:320], "engine": "Bing"})
            if len(results) >= max(1, min(8, int(max_results))):
                break
        return results
    except Exception:
        LOG.exception("Bing web search failed")
        return []

async def perform_paid_web_search(query, max_results=None):
    limit = max(1, min(8, int(max_results or core.PAID_WEB_SEARCH_MAX_RESULTS)))
    hits = await _original_paid_search(query, max_results=limit)
    uid = _search_user_id.get()
    plan = core.current_subscription_plan(int(uid)) if uid is not None else "free"
    if plan in ("pro", "max"):
        bing_hits = await _perform_bing_web_search(query, max_results=limit)
        known = {str(x.get("url") or "").lower() for x in hits}
        hits.extend(x for x in bing_hits if str(x.get("url") or "").lower() not in known)
    hits = hits[:min(8, limit * (2 if plan in ("pro", "max") else 1))]
    capture = _capture.get()
    if capture is not None:
        known = {x.get("url") for x in capture["sources"]}
        for hit in hits:
            if hit.get("url") not in known:
                capture["sources"].append(hit)
                known.add(hit.get("url"))
    return hits

core.selected_provider = selected_provider
core.selected_model = selected_model
core.selected_image_provider = selected_image_provider
core.selected_image_model = selected_image_model
core.get_history = get_history
core.save_history = save_history
core.clear_history = clear_history
core.with_system_prompt = with_system_prompt
core.send_long_reply = send_long_reply
core.perform_paid_web_search = perform_paid_web_search

# The Telegram handler is reused, not reimplemented: reservations, quotas,
# wallet holds, authoritative KayaAI usage reconciliation and refunds stay in core.
class FakeSentMessage:
    def __init__(self, capture, text=""):
        self.capture = capture
        self.text = text
    async def edit_text(self, text, **kwargs):
        self.text = str(text)
        if self.capture is not None:
            self.capture["error"] = self.text
        return self
    async def delete(self):
        return None

class FakeFile:
    def __init__(self, raw: bytes):
        self.raw = raw
    async def download_as_bytearray(self):
        return bytearray(self.raw)

class FakeBot:
    async def get_file(self, file_id):
        raw = _upload_bytes.get()
        if raw is None:
            raise RuntimeError("فایل آپلودشده در دسترس نیست.")
        return FakeFile(raw)

class FakeMessage:
    def __init__(self, user_id: int, text="", caption="", photo=None, document=None):
        self.text = text
        self.caption = caption
        self.photo = photo or []
        self.document = document
        self.chat = type("Chat", (), {"id": int(user_id)})()
        self.from_user = type("User", (), {"id": int(user_id)})()
        self.capture = _capture.get()
    async def reply_text(self, text, **kwargs):
        item = str(text or "")
        if self.capture is not None:
            self.capture["events"].append({"type":"text","text":item})
        return FakeSentMessage(self.capture or {}, item)
    async def reply_photo(self, photo, caption=None, **kwargs):
        value = photo
        try:
            if hasattr(photo,"read"):
                raw = photo.read()
                value = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
            elif isinstance(photo,(bytes,bytearray)):
                value = "data:image/png;base64," + base64.b64encode(bytes(photo)).decode("ascii")
        except Exception:
            value = ""
        if self.capture is not None:
            self.capture["image"] = str(value)
            self.capture["image_caption"] = str(caption or "")
        return FakeSentMessage(self.capture or {}, str(caption or ""))
    async def delete(self):
        return None

class FakeContext:
    def __init__(self, user_id: int, lang: str, user_data=None):
        self.user_data = user_data or {}
        self.user_data["lang"] = lang
        self.application = type("Application", (), {"bot_data": APP_BOT_DATA})()
        self.bot = FakeBot()

class FakeUpdate:
    def __init__(self, user_id: int, message: FakeMessage):
        self.message = message
        self.effective_message = message
        self.effective_user = type("User", (), {"id": int(user_id)})()
        self.effective_chat = type("Chat", (), {"id": int(user_id)})()

APP_BOT_DATA = {"busy_users": set(), "free_last_done": {}}
_USER_LOCKS: dict[int, asyncio.Lock] = {}
_CATALOG_CACHE: dict[str, Any] = {"at": 0.0, "data": None, "lang": ""}
_CATALOG_LOCK = asyncio.Lock()

def user_lock(user_id: int) -> asyncio.Lock:
    if user_id not in _USER_LOCKS:
        _USER_LOCKS[user_id] = asyncio.Lock()
    return _USER_LOCKS[user_id]

async def execute_core_message(user_id: int, lang: str, prompt: str, conversation_id: str,
                               selection: dict, mode: str = "text", raw_file: bytes | None = None,
                               document_text: str = "", web_search: bool = False,
                               project_id: str = "", gpt_id: str = "") -> dict:
    capture = {"answer":"","image":"","image_caption":"","error":"","sources":[],"tail":"","sources_html":"","events":[]}
    user_data = {"lang":lang,"mode":mode,"_user_id":int(user_id),
                 "paid_web_search_mode":"on" if web_search else "off",
                 "app_conversation_id":conversation_id}
    if document_text:
        user_data["_document_text"] = document_text
    bridge_token = _bridge.set({"conversation_id":conversation_id,"selection":selection})
    selection_token = _selection.set({"user_id":int(user_id),**selection})
    core_selection_token = core.APP_REQUEST_SELECTION.set({"user_id":int(user_id),**selection})
    capture_token = _capture.set(capture)
    upload_token = _upload_bytes.set(raw_file)
    search_user_token = _search_user_id.set(int(user_id))
    system_token = _system_context.set(await build_system_context(user_id,project_id,gpt_id))
    try:
        message = FakeMessage(user_id,text=prompt,caption=prompt)
        if mode == "vision":
            message.photo = [type("Photo",(),{"file_id":"upload","file_size":len(raw_file or b"")})()]
        update = FakeUpdate(user_id,message)
        context = FakeContext(user_id,lang,user_data)
        if mode == "vision":
            await core.handle_photo(update,context)
        else:
            await core.handle_text(update,context)
        return capture
    finally:
        _system_context.reset(system_token)
        _search_user_id.reset(search_user_token)
        _upload_bytes.reset(upload_token)
        _capture.reset(capture_token)
        core.APP_REQUEST_SELECTION.reset(core_selection_token)
        _selection.reset(selection_token)
        _bridge.reset(bridge_token)

# ---- Authentication and account linking ----

class PairIn(BaseModel):
    code: str = Field(min_length=8,max_length=8,pattern=r"^\d{8}$")
    device_name: str = Field(default="Android",max_length=100)

class EmailRequestIn(BaseModel):
    email: str = Field(min_length=5,max_length=254)
    device_name: str = Field(default="Android",max_length=100)

class OtpVerifyIn(BaseModel):
    destination: str = Field(min_length=5,max_length=254)
    code: str = Field(min_length=6,max_length=8)
    device_name: str = Field(default="Android",max_length=100)

class PasswordLoginIn(BaseModel):
    email: str
    password: str = Field(min_length=8,max_length=200)
    device_name: str = Field(default="Android",max_length=100)

class GoogleLoginIn(BaseModel):
    id_token: str = Field(min_length=20)
    device_name: str = Field(default="Android",max_length=100)

class PhoneRequestIn(BaseModel):
    phone: str = Field(min_length=7,max_length=24)
    device_name: str = Field(default="Android",max_length=100)

class PhoneVerifyIn(BaseModel):
    phone: str
    code: str = Field(min_length=6,max_length=8)
    device_name: str = Field(default="Android",max_length=100)

class EmailLinkIn(BaseModel):
    email: str
    code: str = Field(min_length=6,max_length=8)

class PhoneLinkIn(BaseModel):
    phone: str
    code: str = Field(min_length=6,max_length=8)

def hash_value(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def normalize_email(value: str) -> str:
    email = str(value or "").strip().lower()
    if not re.fullmatch(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}",email,re.I):
        raise HTTPException(422,"آدرس ایمیل معتبر نیست.")
    return email

def normalize_phone(value: str) -> str:
    phone = re.sub(r"[^\d+]","",str(value or "").strip())
    if not re.fullmatch(r"\+?\d{7,18}",phone):
        raise HTTPException(422,"شماره موبایل معتبر نیست.")
    return phone

def new_user_id() -> int:
    for _ in range(20):
        candidate = secrets.randbelow(8_000_000_000_000_000) + 1_000_000_000_000
        with db() as c:
            exists = c.execute("SELECT 1 FROM app_auth_identities WHERE user_id=? LIMIT 1",(candidate,)).fetchone()
            for table in ("bot_users","wallets","subscriptions","usage"):
                try:
                    exists = exists or c.execute(f"SELECT 1 FROM {table} WHERE user_id=? LIMIT 1",(candidate,)).fetchone()
                except sqlite3.Error:
                    pass
        if not exists and candidate != int(core.ADMIN_ID):
            return candidate
    raise HTTPException(503,"ساخت شناسه حساب جدید ممکن نشد.")

def create_session(user_id: int, device_name: str, ip: str = "") -> dict:
    token = secrets.token_urlsafe(48)
    token_hash = hash_value(token)
    session_id = uuid.uuid4().hex
    created = now_iso()
    expires = (datetime.now(timezone.utc)+timedelta(days=30)).isoformat()
    with db() as c:
        c.execute("""INSERT INTO app_sessions
            (token_hash,user_id,created_at,last_used_at,expires_at,device_name,session_id,last_ip)
            VALUES(?,?,?,?,?,?,?,?)""",
            (token_hash,int(user_id),created,created,expires,device_name[:100],session_id,ip[:80]))
    return {"access_token":token,"token_type":"bearer","expires_at":expires,"session_id":session_id}

def _session_from_token(token: str):
    if not token:
        return None
    token_hash = hash_value(token)
    with db() as c:
        row = c.execute("SELECT * FROM app_sessions WHERE token_hash=?",(token_hash,)).fetchone()
        if not row:
            return None
        exp = row["expires_at"] if "expires_at" in row.keys() else ""
        if exp and str(exp) <= now_iso():
            c.execute("DELETE FROM app_sessions WHERE token_hash=?",(token_hash,))
            return None
        c.execute("UPDATE app_sessions SET last_used_at=? WHERE token_hash=?",(now_iso(),token_hash))
        return {"user_id":int(row["user_id"]),"token_hash":token_hash,"session_id":row["session_id"] if "session_id" in row.keys() else ""}

def token_from_header(authorization: str | None):
    if not authorization:
        return ""
    scheme, _, value = authorization.partition(" ")
    return value.strip() if scheme.lower()=="bearer" else ""

async def current_user(authorization: str | None = Header(default=None)):
    session = _session_from_token(token_from_header(authorization))
    if not session:
        raise HTTPException(401,"نشست معتبر نیست؛ دوباره وارد شوید.")
    return session

async def optional_user(authorization: str | None = Header(default=None)):
    return _session_from_token(token_from_header(authorization))

def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(),salt=salt,n=2**14,r=8,p=1,dklen=32)
    return base64.urlsafe_b64encode(salt+digest).decode()

def password_verify(password: str, encoded: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(encoded.encode())
        salt, expected = raw[:16],raw[16:]
        actual = hashlib.scrypt(password.encode(),salt=salt,n=2**14,r=8,p=1,dklen=32)
        return hmac.compare_digest(actual,expected)
    except Exception:
        return False

def identity_user(provider: str, subject: str, email: str = "", phone: str = "", create: bool = True) -> int:
    with db() as c:
        row = c.execute("SELECT user_id FROM app_auth_identities WHERE provider=? AND subject=?",
                        (provider,subject)).fetchone()
        if row:
            uid=int(row["user_id"])
            c.execute("UPDATE app_auth_identities SET last_login_at=?,email=CASE WHEN ?='' THEN email ELSE ? END WHERE provider=? AND subject=?",
                      (now_iso(),email,email,provider,subject))
            return uid
        if email:
            row = c.execute("""SELECT user_id FROM app_auth_identities
                WHERE lower(email)=lower(?) AND provider IN ('email','google') ORDER BY created_at LIMIT 1""",(email,)).fetchone()
            if row:
                uid=int(row["user_id"])
                c.execute("""INSERT INTO app_auth_identities(provider,subject,user_id,email,phone,password_hash,created_at,last_login_at)
                    VALUES(?,?,?,?,?,?,?,?)""",(provider,subject,uid,email,phone,"",now_iso(),now_iso()))
                return uid
        if phone:
            row = c.execute("SELECT user_id FROM app_auth_identities WHERE phone=? LIMIT 1",(phone,)).fetchone()
            if row:
                uid=int(row["user_id"])
                c.execute("""INSERT INTO app_auth_identities(provider,subject,user_id,email,phone,password_hash,created_at,last_login_at)
                    VALUES(?,?,?,?,?,?,?,?)""",(provider,subject,uid,email,phone,"",now_iso(),now_iso()))
                return uid
    if not create:
        raise HTTPException(404,"حسابی با این مشخصات پیدا نشد.")
    uid = new_user_id()
    with db() as c:
        c.execute("""INSERT INTO app_auth_identities(provider,subject,user_id,email,phone,password_hash,created_at,last_login_at)
            VALUES(?,?,?,?,?,?,?,?)""",(provider,subject,uid,email,phone,"",now_iso(),now_iso()))
    return uid

def _merge_user_table(c, table: str, source: int, target: int):
    cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
    if "user_id" not in cols:
        return
    if table == "wallets":
        src = c.execute("SELECT * FROM wallets WHERE user_id=?",(source,)).fetchone()
        dst = c.execute("SELECT * FROM wallets WHERE user_id=?",(target,)).fetchone()
        if src:
            if dst:
                c.execute("""UPDATE wallets SET balance_tenths=balance_tenths+?,
                    purchased_tenths=purchased_tenths+?,spent_tenths=spent_tenths+?,
                    text_messages=text_messages+?,image_count=image_count+? WHERE user_id=?""",
                    (src["balance_tenths"],src["purchased_tenths"],src["spent_tenths"],src["text_messages"],src["image_count"],target))
                c.execute("DELETE FROM wallets WHERE user_id=?",(source,))
            else:
                c.execute("UPDATE wallets SET user_id=? WHERE user_id=?",(target,source))
        return
    if table == "subscriptions":
        src=c.execute("SELECT * FROM subscriptions WHERE user_id=?",(source,)).fetchone()
        dst=c.execute("SELECT * FROM subscriptions WHERE user_id=?",(target,)).fetchone()
        if src:
            if not dst:
                c.execute("UPDATE subscriptions SET user_id=? WHERE user_id=?",(target,source))
            else:
                src_active=str(src["expires_at"])>now_iso()
                dst_active=str(dst["expires_at"])>now_iso()
                if src_active and dst_active and str(src["plan"])!=str(dst["plan"]):
                    raise ValueError("Two active subscriptions with different plans require manual account review.")
                if src_active and dst_active:
                    remaining_src=max(0,(datetime.fromisoformat(str(src["expires_at"]))-datetime.now(timezone.utc)).total_seconds())
                    remaining_dst=max(0,(datetime.fromisoformat(str(dst["expires_at"]))-datetime.now(timezone.utc)).total_seconds())
                    expiry=(datetime.now(timezone.utc)+timedelta(seconds=remaining_src+remaining_dst)).isoformat()
                    c.execute("UPDATE subscriptions SET expires_at=?,starts_at=?,updated_at=? WHERE user_id=?",
                              (expiry,min(str(src["starts_at"]),str(dst["starts_at"])),now_iso(),target))
                elif src_active and not dst_active:
                    c.execute("""UPDATE subscriptions SET plan=?,starts_at=?,expires_at=?,nsfw_enabled=?,
                        nsfw_text_locked=?,nsfw_image_locked=?,web_search_enabled=?,updated_at=? WHERE user_id=?""",
                        (src["plan"],src["starts_at"],src["expires_at"],src["nsfw_enabled"],src["nsfw_text_locked"],
                         src["nsfw_image_locked"],src["web_search_enabled"],now_iso(),target))
                c.execute("DELETE FROM subscriptions WHERE user_id=?",(source,))
        return
    if table in ("free_usage","subscription_daily_usage","vip_daily_usage"):
        key_cols = {
            "free_usage":["day","kind"],
            "subscription_daily_usage":["day"],
            "vip_daily_usage":["day"],
        }[table]
        value_cols = {
            "free_usage":["count"],
            "subscription_daily_usage":["text_count","image_count","image_analysis_count"],
            "vip_daily_usage":["tenths"],
        }[table]
        rows=c.execute(f"SELECT * FROM {table} WHERE user_id=?",(source,)).fetchall()
        for row in rows:
            where=" AND ".join(f"{k}=?" for k in key_cols)
            vals=[row[k] for k in key_cols]
            dst=c.execute(f"SELECT * FROM {table} WHERE user_id=? AND {where}",(target,*vals)).fetchone()
            if dst:
                assigns=",".join(f"{k}={k}+?" for k in value_cols)
                c.execute(f"UPDATE {table} SET {assigns} WHERE user_id=? AND {where}",
                          (*[int(row[k] or 0) for k in value_cols],target,*vals))
                c.execute(f"DELETE FROM {table} WHERE user_id=? AND {where}",(source,*vals))
            else:
                c.execute(f"UPDATE {table} SET user_id=? WHERE user_id=? AND {where}",(target,source,*vals))
        return
    if table == "app_daily_feature_usage":
        rows=c.execute("SELECT * FROM app_daily_feature_usage WHERE user_id=?",(source,)).fetchall()
        for row in rows:
            dst=c.execute("SELECT count FROM app_daily_feature_usage WHERE user_id=? AND day=? AND feature=?",
                          (target,row["day"],row["feature"])).fetchone()
            if dst:
                c.execute("UPDATE app_daily_feature_usage SET count=count+? WHERE user_id=? AND day=? AND feature=?",
                          (row["count"],target,row["day"],row["feature"]))
                c.execute("DELETE FROM app_daily_feature_usage WHERE user_id=? AND day=? AND feature=?",
                          (source,row["day"],row["feature"]))
            else:
                c.execute("UPDATE app_daily_feature_usage SET user_id=? WHERE user_id=? AND day=? AND feature=?",
                          (target,source,row["day"],row["feature"]))
        return
    if table == "app_rate_limits":
        rows=c.execute("SELECT * FROM app_rate_limits WHERE user_id=?",(source,)).fetchall()
        for row in rows:
            dst=c.execute("SELECT last_at FROM app_rate_limits WHERE user_id=? AND feature=?",
                          (target,row["feature"])).fetchone()
            if dst:
                c.execute("UPDATE app_rate_limits SET last_at=MAX(last_at,?) WHERE user_id=? AND feature=?",
                          (row["last_at"],target,row["feature"]))
                c.execute("DELETE FROM app_rate_limits WHERE user_id=? AND feature=?",(source,row["feature"]))
            else:
                c.execute("UPDATE app_rate_limits SET user_id=? WHERE user_id=? AND feature=?",
                          (target,source,row["feature"]))
        return
    if table == "paid_feature_settings":
        rows=c.execute("SELECT * FROM paid_feature_settings WHERE user_id=?",(source,)).fetchall()
        for row in rows:
            dst=c.execute("SELECT enabled FROM paid_feature_settings WHERE user_id=? AND feature=?",(target,row["feature"])).fetchone()
            if dst:
                c.execute("UPDATE paid_feature_settings SET enabled=MAX(enabled,?),updated_at=? WHERE user_id=? AND feature=?",
                          (row["enabled"],now_iso(),target,row["feature"]))
                c.execute("DELETE FROM paid_feature_settings WHERE user_id=? AND feature=?",(source,row["feature"]))
            else:
                c.execute("UPDATE paid_feature_settings SET user_id=? WHERE user_id=? AND feature=?",
                          (target,source,row["feature"]))
        return
    if table == "referrals":
        c.execute("UPDATE referrals SET referrer_user_id=? WHERE referrer_user_id=?",(target,source))
        duplicate=c.execute("SELECT referred_user_id FROM referrals WHERE referred_user_id=?",(target,)).fetchone()
        if duplicate:
            c.execute("DELETE FROM referrals WHERE referred_user_id=?",(source,))
        else:
            c.execute("UPDATE referrals SET referred_user_id=? WHERE referred_user_id=?",(target,source))
        return
    if table in ("settings","image_settings","user_models","user_lang"):
        rows=c.execute(f"SELECT * FROM {table} WHERE user_id=?",(source,)).fetchall()
        for row in rows:
            data=dict(row)
            data["user_id"]=target
            names=list(data.keys())
            marks=",".join("?" for _ in names)
            c.execute(f"INSERT OR IGNORE INTO {table} ({','.join(names)}) VALUES ({marks})",
                      [data[n] for n in names])
        c.execute(f"DELETE FROM {table} WHERE user_id=?",(source,))
        return
    if table == "bot_users":
        src=c.execute("SELECT * FROM bot_users WHERE user_id=?",(source,)).fetchone()
        dst=c.execute("SELECT * FROM bot_users WHERE user_id=?",(target,)).fetchone()
        if src and dst:
            cols={r[1] for r in c.execute("PRAGMA table_info(bot_users)").fetchall()}
            updates=[]
            args=[]
            for col in ("username","first_name","last_name","lang"):
                if col in cols and not dst[col] and src[col]:
                    updates.append(f"{col}=?"); args.append(src[col])
            if "last_seen" in cols:
                updates.append("last_seen=MAX(COALESCE(last_seen,0),COALESCE(?,0))"); args.append(src["last_seen"])
            if updates:
                c.execute("UPDATE bot_users SET "+",".join(updates)+" WHERE user_id=?",(*args,target))
            c.execute("DELETE FROM bot_users WHERE user_id=?",(source,))
        elif src:
            c.execute("UPDATE bot_users SET user_id=? WHERE user_id=?",(target,source))
        return
    # Tables with append-only records can be moved without losing their row IDs.
    indexes=c.execute(f"PRAGMA index_list({table})").fetchall()
    unique_user_index=False
    for idx in indexes:
        if int(idx["unique"]):
            cols2=[x[2] for x in c.execute(f"PRAGMA index_info({idx['name']})").fetchall()]
            if "user_id" in cols2:
                unique_user_index=True
                break
    if not unique_user_index:
        c.execute(f"UPDATE {table} SET user_id=? WHERE user_id=?",(target,source))
        if "chat_id" in cols:
            try: c.execute(f"UPDATE {table} SET chat_id=? WHERE user_id=? AND chat_id=?",(target,target,source))
            except sqlite3.Error: pass
        return
    rows=c.execute(f"SELECT * FROM {table} WHERE user_id=?",(source,)).fetchall()
    for row in rows:
        data=dict(row); data["user_id"]=target
        names=list(data.keys()); marks=",".join("?" for _ in names)
        c.execute(f"INSERT OR IGNORE INTO {table} ({','.join(names)}) VALUES ({marks})",[data[n] for n in names])
    c.execute(f"DELETE FROM {table} WHERE user_id=?",(source,))

def merge_accounts(source_user_id: int, target_user_id: int):
    source=int(source_user_id); target=int(target_user_id)
    if source==target:
        return
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        tables=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
        # Keep account identities and sessions attached to the canonical Telegram ID.
        for table in tables:
            if table in ("app_auth_otps","app_account_merges"):
                continue
            try:
                _merge_user_table(c,table,source,target)
            except Exception:
                LOG.exception("Account merge stopped at table %s",table)
                raise HTTPException(409,f"اتصال حساب به‌دلیل تعارض داده در جدول {table} انجام نشد؛ هیچ تغییری ثبت نشد.")
        c.execute("INSERT INTO app_account_merges(source_user_id,target_user_id,created_at,detail) VALUES(?,?,?,?)",
                  (source,target,now_iso(),"atomic account identity merge"))

def _issue_otp(channel: str, destination: str) -> str:
    code=f"{secrets.randbelow(1_000_000):06d}"
    stamp=datetime.now(timezone.utc)
    with db() as c:
        recent=c.execute("SELECT COUNT(*) FROM app_auth_otps WHERE channel=? AND destination=? AND created_at>?",
                         (channel,destination,(stamp-timedelta(minutes=15)).isoformat())).fetchone()[0]
        if int(recent)>=3:
            raise HTTPException(429,"برای این مقصد بیش از حد کد درخواست شده است؛ ۱۵ دقیقه دیگر تلاش کنید.")
        c.execute("INSERT INTO app_auth_otps(channel,destination,code_hash,expires_at,created_at) VALUES(?,?,?,?,?)",
                  (channel,destination,hash_value(code),(stamp+timedelta(minutes=5)).isoformat(),stamp.isoformat()))
    return code

def _verify_otp(channel: str, destination: str, code: str):
    failure = None
    with db() as c:
        row=c.execute("""SELECT * FROM app_auth_otps WHERE channel=? AND destination=?
            AND consumed_at='' ORDER BY id DESC LIMIT 1""",(channel,destination)).fetchone()
        if not row or str(row["expires_at"])<=now_iso() or int(row["attempts"])>=5:
            failure = "کد تأیید نامعتبر یا منقضی شده است."
        elif not hmac.compare_digest(str(row["code_hash"]),hash_value(code)):
            c.execute("UPDATE app_auth_otps SET attempts=attempts+1 WHERE id=?",(row["id"],))
            failure = "کد تأیید اشتباه است."
        else:
            c.execute("UPDATE app_auth_otps SET consumed_at=? WHERE id=? AND consumed_at=''",(now_iso(),row["id"]))
    if failure:
        raise HTTPException(400,failure)

async def _send_email_otp(email: str, code: str):
    host=os.getenv("SMTP_HOST","").strip()
    if not host:
        if os.getenv("EMAIL_OTP_DEV_MODE","0")=="1":
            return
        raise HTTPException(503,"ورود ایمیلی هنوز پیکربندی نشده است؛ SMTP را در بک‌اند تنظیم کنید.")
    port=int(os.getenv("SMTP_PORT","587"))
    msg=EmailMessage()
    msg["Subject"]="کد ورود Drn AI"
    msg["From"]=os.getenv("SMTP_FROM") or os.getenv("SMTP_USER","")
    msg["To"]=email
    msg.set_content(f"کد ورود Drn AI شما: {code}\nاین کد تا ۵ دقیقه معتبر است و نباید با کسی به اشتراک گذاشته شود.")
    def send():
        with smtplib.SMTP(host,port,timeout=20) as server:
            if os.getenv("SMTP_USE_TLS","1")=="1":
                server.starttls()
            user=os.getenv("SMTP_USER","")
            if user:
                server.login(user,os.getenv("SMTP_PASSWORD",""))
            server.send_message(msg)
    try:
        await asyncio.to_thread(send)
    except Exception as exc:
        LOG.exception("Email OTP delivery failed")
        raise HTTPException(502,"ارسال کد ایمیل ناموفق بود.") from exc

async def _send_sms_otp(phone: str, code: str):
    url=os.getenv("SMS_API_URL","").strip()
    key=os.getenv("SMS_API_KEY","").strip()
    if not url or not key:
        raise HTTPException(503,"ورود موبایلی هنوز پیکربندی نشده است؛ درگاه پیامک را تنظیم کنید.")
    payload={"to":phone,"message":f"کد ورود Drn AI: {code}","sender":os.getenv("SMS_SENDER_ID","")}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response=await client.post(url,json=payload,headers={"Authorization":f"Bearer {key}"})
        if response.status_code>=300:
            raise RuntimeError(f"SMS gateway HTTP {response.status_code}")
    except Exception as exc:
        LOG.exception("SMS OTP delivery failed")
        raise HTTPException(502,"ارسال پیامک ناموفق بود.") from exc

async def _create_login_response(user_id: int, device: str, request: Request):
    session=create_session(user_id,device,request.client.host if request.client else "")
    return {**session,"user_id":int(user_id)}

@app.post("/v1/auth/pair")
async def auth_pair(body: PairIn, request: Request, linked: dict | None = Depends(optional_user)):
    digest=hash_value(body.code)
    with db() as c:
        row=c.execute("SELECT user_id,expires_at FROM app_pair_codes WHERE code_hash=?",(digest,)).fetchone()
        if not row or str(row["expires_at"])<=now_iso():
            raise HTTPException(400,"کد اتصال نامعتبر یا منقضی شده است.")
        telegram_uid=int(row["user_id"])
    if linked and int(linked["user_id"])!=telegram_uid:
        merge_accounts(int(linked["user_id"]),telegram_uid)
    # A Telegram identity is the canonical Drn account ID for linked bot users.
    with db() as c:
        existing=c.execute("SELECT user_id FROM app_auth_identities WHERE provider='telegram' AND subject=?",(str(telegram_uid),)).fetchone()
        if existing and int(existing["user_id"])!=telegram_uid:
            merge_accounts(int(existing["user_id"]),telegram_uid)
        c.execute("""INSERT INTO app_auth_identities(provider,subject,user_id,email,phone,password_hash,created_at,last_login_at)
            VALUES('telegram',?,?, '', '', '', ?, ?)
            ON CONFLICT(provider,subject) DO UPDATE SET user_id=excluded.user_id,last_login_at=excluded.last_login_at""",
            (str(telegram_uid),telegram_uid,now_iso(),now_iso()))
    with db() as c:
        c.execute("DELETE FROM app_pair_codes WHERE code_hash=?",(digest,))
    return await _create_login_response(telegram_uid,body.device_name,request)

@app.post("/v1/auth/link/telegram")
async def link_telegram(body: PairIn, request: Request, user=Depends(current_user)):
    return await auth_pair(body,request,linked=user)

@app.post("/v1/auth/email/request")
async def email_request(body: EmailRequestIn):
    email=normalize_email(body.email)
    code=_issue_otp("email",email)
    await _send_email_otp(email,code)
    result={"sent":True,"expires_in_seconds":300}
    if os.getenv("EMAIL_OTP_DEV_MODE","0")=="1":
        result["debug_code"]=code
    return result

@app.post("/v1/auth/email/verify")
async def email_verify(body: OtpVerifyIn, request: Request):
    email=normalize_email(body.destination)
    _verify_otp("email",email,body.code)
    uid=identity_user("email",email,email=email)
    return await _create_login_response(uid,body.device_name,request)

@app.post("/v1/auth/email/password")
async def email_password(body: PasswordLoginIn, request: Request):
    email=normalize_email(body.email)
    with db() as c:
        row=c.execute("SELECT user_id,password_hash FROM app_auth_identities WHERE provider='email' AND subject=?",(email,)).fetchone()
    if not row or not row["password_hash"] or not password_verify(body.password,row["password_hash"]):
        raise HTTPException(401,"ایمیل یا رمز عبور اشتباه است.")
    with db() as c:
        c.execute("UPDATE app_auth_identities SET last_login_at=? WHERE provider='email' AND subject=?",(now_iso(),email))
    return await _create_login_response(int(row["user_id"]),body.device_name,request)

@app.post("/v1/auth/email/set-password")
async def email_set_password(body: PasswordLoginIn, user=Depends(current_user)):
    email=normalize_email(body.email)
    with db() as c:
        row=c.execute("SELECT 1 FROM app_auth_identities WHERE user_id=? AND provider='email' AND subject=?",
                      (user["user_id"],email)).fetchone()
        if not row:
            raise HTTPException(404,"ابتدا با کد ایمیل وارد شوید تا ایمیل به حساب متصل شود.")
        c.execute("UPDATE app_auth_identities SET password_hash=?,last_login_at=? WHERE user_id=? AND provider='email' AND subject=?",
                  (password_hash(body.password),now_iso(),user["user_id"],email))
    return {"password_set":True}

@app.post("/v1/auth/phone/request")
async def phone_request(body: PhoneRequestIn):
    phone=normalize_phone(body.phone)
    code=_issue_otp("phone",phone)
    await _send_sms_otp(phone,code)
    return {"sent":True,"expires_in_seconds":300}

@app.post("/v1/auth/phone/verify")
async def phone_verify(body: PhoneVerifyIn, request: Request):
    phone=normalize_phone(body.phone)
    _verify_otp("phone",phone,body.code)
    uid=identity_user("phone",phone,phone=phone)
    return await _create_login_response(uid,body.device_name,request)

@app.post("/v1/auth/email/link")
async def link_email(body: EmailLinkIn,user=Depends(current_user)):
    email=normalize_email(body.email)
    _verify_otp("email",email,body.code)
    other=identity_user("email",email,email=email)
    if other!=int(user["user_id"]):
        merge_accounts(other,int(user["user_id"]))
    return {"linked":True,"provider":"email"}

@app.post("/v1/auth/phone/link")
async def link_phone(body: PhoneLinkIn,user=Depends(current_user)):
    phone=normalize_phone(body.phone)
    _verify_otp("phone",phone,body.code)
    other=identity_user("phone",phone,phone=phone)
    if other!=int(user["user_id"]):
        merge_accounts(other,int(user["user_id"]))
    return {"linked":True,"provider":"phone"}

@app.post("/v1/auth/google/link")
async def link_google(body: GoogleLoginIn,user=Depends(current_user)):
    client_id=os.getenv("GOOGLE_OAUTH_CLIENT_ID","").strip()
    if not client_id: raise HTTPException(503,"ورود Google هنوز پیکربندی نشده است.")
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
        info=id_token.verify_oauth2_token(body.id_token,google_requests.Request(),client_id)
        if not info.get("email_verified") or not info.get("sub") or not info.get("email"):
            raise ValueError("Google account is not verified.")
    except Exception as exc:
        raise HTTPException(401,"توکن Google معتبر نیست.") from exc
    email=normalize_email(info["email"])
    other=identity_user("google",str(info["sub"]),email=email)
    if other!=int(user["user_id"]):
        merge_accounts(other,int(user["user_id"]))
    return {"linked":True,"provider":"google"}

@app.post("/v1/auth/google")
async def google_login(body: GoogleLoginIn, request: Request):
    client_id=os.getenv("GOOGLE_OAUTH_CLIENT_ID","").strip()
    if not client_id:
        raise HTTPException(503,"ورود Google هنوز پیکربندی نشده است.")
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
        info=id_token.verify_oauth2_token(body.id_token,google_requests.Request(),client_id)
        if not info.get("email_verified") or not info.get("sub") or not info.get("email"):
            raise ValueError("Google account is not verified.")
    except Exception as exc:
        raise HTTPException(401,"توکن Google معتبر نیست.") from exc
    email=normalize_email(info["email"])
    uid=identity_user("google",str(info["sub"]),email=email)
    return await _create_login_response(uid,body.device_name,request)

@app.post("/v1/auth/logout")
async def logout(user=Depends(current_user)):
    with db() as c:
        c.execute("DELETE FROM app_sessions WHERE token_hash=?",(user["token_hash"],))
    return {"logged_out":True}

@app.get("/v1/auth/sessions")
async def list_sessions(user=Depends(current_user)):
    with db() as c:
        rows=c.execute("""SELECT session_id,device_name,created_at,last_used_at,expires_at,token_hash
            FROM app_sessions WHERE user_id=? ORDER BY last_used_at DESC""",(user["user_id"],)).fetchall()
    return {"sessions":[{"id":r["session_id"],"device":r["device_name"],"created_at":r["created_at"],
                         "last_used_at":r["last_used_at"],"expires_at":r["expires_at"],
                         "current":r["token_hash"]==user["token_hash"]} for r in rows]}

@app.delete("/v1/auth/sessions/{session_id}")
async def revoke_session(session_id: str,user=Depends(current_user)):
    with db() as c:
        changed=c.execute("DELETE FROM app_sessions WHERE user_id=? AND session_id=?",
                          (user["user_id"],session_id)).rowcount
    if not changed:
        raise HTTPException(404,"نشست پیدا نشد.")
    return {"revoked":True}

# ---- Models and account data ----

def personalize_catalog(cached: dict, user_id: int):
    result=[]
    try:
        popular_ids={str(r["model"]) for r in core.model_usage_summary(user_id)[:3]}
    except Exception:
        popular_ids=set()
    for base in cached.get("_base",[]):
        item=dict(base)
        if item["tier"]=="paid":
            if item["kind"]=="image":
                unlocked=core._paid_image_unlock_status(user_id)[0]
                item["available"]=bool(unlocked and core.subscription_model_allowed(user_id,item["id"],"image"))
                item["required_plan"]=core.subscription_model_required_plan(item["id"],"image")
                if not unlocked and item["required_plan"]=="go":
                    item["required_plan"]="plus"
            else:
                item["available"]=core.subscription_model_allowed(user_id,item["id"],"text")
                item["required_plan"]=core.subscription_model_required_plan(item["id"],"text")
        else:
            item["available"]=True
            item["required_plan"]="free"
        searchable=(str(item.get("id",""))+" "+str(item.get("name",""))).lower()
        tags=[]
        if any(x in searchable for x in ("flash","nano","haiku")): tags.append("fast")
        if item.get("required_plan") in ("pro","max"): tags.append("advanced")
        if str(item.get("id","")) in popular_ids: tags.append("popular")
        if item.get("kind")=="image": tags.append("image")
        item["tags"]=tags
        result.append(item)
    return {"models":[{k:v for k,v in m.items() if k!="provider"} for m in result],
            "_internal":result,"warnings":cached.get("warnings",[])}

async def model_catalog(user_id: int, lang: str = "fa", refresh: bool = False):
    if not refresh and _CATALOG_CACHE["data"] and _CATALOG_CACHE["lang"]==lang and time.time()-_CATALOG_CACHE["at"]<300:
        return personalize_catalog(_CATALOG_CACHE["data"],user_id)
    async with _CATALOG_LOCK:
        if not refresh and _CATALOG_CACHE["data"] and time.time()-_CATALOG_CACHE["at"]<300:
            cached=_CATALOG_CACHE["data"]
            return personalize_catalog(cached,user_id)
        models=[]
        failures=[]
        try:
            free,providers,errs=await core.fetch_curated_free_text_models(lang)
            failures.extend(errs or [])
            for item,provider in zip(free,providers):
                mid,label,tier,desc=item
                models.append({"id":mid,"name":core.hide_providers(core.clean_model_label(label),lang),
                    "kind":"text","tier":"free","category":"free","description":desc,
                    "available":True,"required_plan":"free","provider":provider})
        except Exception as exc:
            failures.append(str(exc)[:200])
        try:
            for mid,label in core.get_kaya_fixed_models(lang,user_id=user_id):
                required=core.subscription_model_required_plan(mid,"text")
                models.append({"id":mid,"name":core.hide_providers(core.clean_model_label(label),lang),
                    "kind":"text","tier":"paid","category":"paid","description":"مدل زبانی پیشرفته Drn AI",
                    "available":core.subscription_model_allowed(user_id,mid,"text"),
                    "required_plan":required,"provider":"kaya"})
        except Exception as exc:
            failures.append(str(exc)[:200])
        try:
            for mid,label,tier,note,*_ in await core.fetch_horde_image_models():
                models.append({"id":mid,"name":core.hide_providers(core.clean_model_label(label),lang),
                    "kind":"image","tier":"free","category":"free","description":note,
                    "available":True,"required_plan":"free","provider":"horde"})
        except Exception as exc:
            failures.append(str(exc)[:200])
        try:
            for mid,label in core.get_kaya_image_models(lang):
                required=core.subscription_model_required_plan(mid,"image")
                unlocked=core._paid_image_unlock_status(user_id)[0]
                models.append({"id":mid,"name":core.hide_providers(core.clean_model_label(label),lang),
                    "kind":"image","tier":"paid","category":"paid","description":"مدل تولید تصویر Drn AI",
                    "available":bool(unlocked and core.subscription_model_allowed(user_id,mid,"image")),
                    "required_plan":required,"provider":"kaya"})
        except Exception as exc:
            failures.append(str(exc)[:200])
        # Cache only the live catalog; entitlement is recalculated per account.
        base=[{k:v for k,v in m.items() if k not in ("available","required_plan")} for m in models]
        cached={"_base":base,"warnings":(["برخی فهرست‌های مدل موقتاً در دسترس نبودند."] if failures else [])}
        _CATALOG_CACHE.update({"at":time.time(),"data":cached,"lang":lang})
        return personalize_catalog(cached,user_id)

@app.get("/v1/models")
async def get_models(kind: str = "all", refresh: bool = False, user=Depends(current_user)):
    lang=core.get_user_lang(user["user_id"])
    data=await model_catalog(user["user_id"],lang,refresh)
    plan=core.current_subscription_plan(user["user_id"])
    # The client adds one synthetic Drn AI automatic entry to each dropdown.
    # Return only catalog models here to keep DropdownButton values unique.
    models=[m for m in data["_internal"] if m.get("tier") in ("free","paid")]
    if kind in ("text","image"):
        models=[m for m in models if m["kind"]==kind]
    return {"models":[{k:v for k,v in m.items() if k!="provider"} for m in models],
            "warnings":data["warnings"],"updated_at":datetime.fromtimestamp(_CATALOG_CACHE["at"],timezone.utc).isoformat()}

def get_plan_expiry(user_id: int):
    with db() as c:
        row=c.execute("SELECT plan,starts_at,expires_at FROM subscriptions WHERE user_id=?",(int(user_id),)).fetchone()
    return dict(row) if row else None

def quota_snapshot(user_id: int):
    plan=core.current_subscription_plan(user_id)
    if plan=="free":
        text_used=core.free_usage_count(user_id,"text")
        image_analysis_used=core.free_usage_count(user_id,"image_analysis")
        image_used=core.free_usage_count(user_id,"image")
        text_limit=int(core.FREE_TEXT_DAILY_LIMIT)
        image_analysis_limit=int(core.FREE_IMAGE_ANALYSIS_DAILY_LIMIT)
        image_limit=int(core.FREE_IMAGE_DAILY_LIMIT)
    else:
        text_used,image_used=core.subscription_usage(user_id)
        text_limit,image_analysis_limit,image_limit=core.subscription_limits(plan)
        with db() as c:
            row=c.execute("SELECT image_analysis_count FROM subscription_daily_usage WHERE user_id=? AND day=?",
                          (int(user_id),core.tehran_day())).fetchone()
        image_analysis_used=int(row[0]) if row else 0
        image_analysis_limit=int(image_limit)
    return {
        "plan":plan,"day":core.tehran_day(),
        "text":{"used":int(text_used),"limit":int(text_limit),"remaining":max(0,int(text_limit)-int(text_used))},
        "image_analysis":{"used":int(image_analysis_used),"limit":int(image_analysis_limit),"remaining":max(0,int(image_analysis_limit)-int(image_analysis_used))},
        "image_generation":{"used":int(image_used),"limit":int(image_limit),"remaining":max(0,int(image_limit)-int(image_used))},
    }

@app.get("/v1/me")
async def me(user=Depends(current_user)):
    uid=user["user_id"]
    wallet=core.wallet_balance(uid)
    sub=get_plan_expiry(uid)
    settings=read_settings(uid)
    with db() as c:
        identities=c.execute("SELECT provider,email,phone FROM app_auth_identities WHERE user_id=?",(uid,)).fetchall()
    return {
        "user_id":uid,"plan":core.current_subscription_plan(uid),
        "subscription":sub,
        "wallet":{"balance":int(wallet["balance_tenths"])/10,"purchased":int(wallet["purchased_tenths"])/10,
                  "spent":int(wallet["spent_tenths"])/10},
        "quotas":quota_snapshot(uid),"settings":settings,
        "identities":[{"provider":r["provider"],"email":r["email"],"phone":r["phone"]} for r in identities],
        "telegram_linked":any(r["provider"]=="telegram" for r in identities),
        "is_admin":int(uid)==int(core.ADMIN_ID),
        "admin_session_active":bool(core.admin_session_active(int(uid))) if int(uid)==int(core.ADMIN_ID) else False,
    }

@app.get("/v1/plans")
async def plans(user=Depends(current_user)):
    uid=user["user_id"]
    result=[]
    for plan in ("free","go","plus","pro","max"):
        text_limit,image_analysis_limit,image_generation_limit=core.subscription_limits(plan)
        price=0 if plan=="free" else int(core.SUBSCRIPTION_PRICES_TOMAN[plan])
        grant=0 if plan=="free" else int(core.subscription_grant_tenths(plan))/10
        result.append({"id":plan,"price_toman":price,"duration_days":30 if plan!="free" else None,
            "grant_tokens":grant,"daily_text":int(text_limit),"daily_image_analysis":int(image_analysis_limit),
            "daily_image_generation":int(image_generation_limit),"active":core.current_subscription_plan(uid)==plan,
            "details_html":core.subscription_plan_detail_text(plan,lang=core.get_user_lang(uid))})
    return {"plans":result,"current":core.current_subscription_plan(uid)}

@app.get("/v1/wallet")
async def wallet(user=Depends(current_user)):
    uid=user["user_id"]
    row=core.wallet_balance(uid)
    with db() as c:
        tx=c.execute("SELECT id,delta_tenths,kind,description,created_at FROM wallet_transactions WHERE user_id=? ORDER BY id DESC LIMIT 50",(uid,)).fetchall()
    return {"balance":int(row["balance_tenths"])/10,"purchased":int(row["purchased_tenths"])/10,
            "spent":int(row["spent_tenths"])/10,
            "transactions":[{"id":r["id"],"delta":int(r["delta_tenths"])/10,"kind":r["kind"],
                             "description":r["description"],"created_at":r["created_at"]} for r in tx]}

@app.get("/v1/usage/recent")
async def recent_token_usage(user=Depends(current_user)):
    """Return the seven latest real paid text/image ledger debits with model labels."""
    uid=int(user["user_id"])
    lang=core.get_user_lang(uid)
    catalog=await model_catalog(uid,lang)
    model_names={str(m.get("id")):str(m.get("name") or core.short_model_name(m.get("id")))
                 for m in catalog.get("_internal",[])}
    with db() as c:
        rows=c.execute(
            """SELECT kind,model,sale_tenths AS amount_tenths,ts AS created_at
               FROM paid_ledger
               WHERE user_id=? AND kind IN ('text','image') AND sale_tenths>0
               ORDER BY ts DESC,id DESC LIMIT 7""",
            (uid,),
        ).fetchall()
    return {"items":[
        {"amount":int(row["amount_tenths"])/10,
         "created_at":row["created_at"],
         "kind":str(row["kind"]),
         "model":str(row["model"]),
         "model_name":model_names.get(str(row["model"]),core.short_model_name(row["model"]))}
        for row in rows
    ]}


@app.get("/v1/library")
async def library_items(filter: str = "all", limit: int = 100, user=Depends(current_user)):
    selected=str(filter or "all").lower()
    if selected not in ("all","images","uploads"):
        raise HTTPException(422,"فیلتر Library نامعتبر است.")
    limit=max(1,min(200,int(limit)))
    where="user_id=?"
    params=[int(user["user_id"])]
    if selected=="images":
        where+=" AND mime LIKE 'image/%'"
    elif selected=="uploads":
        where+=" AND category='upload'"
    with db() as c:
        rows=c.execute("SELECT id,category,filename,mime,size,content_data,model_id,conversation_id,created_at FROM app_library_items WHERE "+where+" ORDER BY id DESC LIMIT ?",(*params,limit)).fetchall()
    return {"items":[dict(row) for row in rows]}


@app.get("/v1/usage")
async def usage(user=Depends(current_user)):
    uid=user["user_id"]
    rows,total=core.usage_summary(uid)
    models=core.model_usage_summary(uid)
    is_free=core.current_subscription_plan(uid)=="free"
    if is_free and models:
        models=[{"model":"Drn AI","n":sum(int(r["n"] or 0) for r in models),
                 "ok":sum(int(r["ok"] or 0) for r in models),
                 "errors":sum(int(r["errors"] or 0) for r in models),
                 "tokens":sum(int(r["tokens"] or 0) for r in models)}]
    return {"total":{"requests":int(total["n"] or 0),"tokens":int(total["tokens"] or 0),"pending":int(total["pending"] or 0)},
            "providers":[{"requests":int(r["n"]),"tokens":int(r["tokens"] or 0),"success":int(r["ok"] or 0),
                          "errors":int(r["errors"] or 0),"pending":int(r["pending"] or 0)} for r in rows],
            "models":[{"model":("Drn AI" if is_free else core.short_model_name(r["model"])),"requests":int(r["n"]),
                       "success":int(r["ok"] or 0),"errors":int(r["errors"] or 0),
                       "tokens":int(r["tokens"] or 0)} for r in models],
            "quotas":quota_snapshot(uid)}

# ---- Conversations, projects, GPTs and memory ----

class ConversationIn(BaseModel):
    title: str = Field(default="گفت‌وگوی جدید",max_length=120)
    model_id: str = Field(default="",max_length=200)
    project_id: str = Field(default="",max_length=64)
    gpt_id: str = Field(default="",max_length=64)

class RenameIn(BaseModel):
    title: str = Field(min_length=1,max_length=120)

def owned_conversation(user_id: int, conv_id: str):
    with db() as c:
        row=c.execute("SELECT * FROM app_conversations WHERE id=? AND user_id=?",(conv_id,int(user_id))).fetchone()
    if not row:
        raise HTTPException(404,"گفت‌وگو پیدا نشد.")
    return row

@app.get("/v1/conversations")
async def conversations(user=Depends(current_user)):
    with db() as c:
        rows=c.execute("""SELECT id,title,model_id,project_id,gpt_id,created_at,updated_at
            FROM app_conversations WHERE user_id=? AND archived=0 ORDER BY updated_at DESC LIMIT 200""",
            (user["user_id"],)).fetchall()
    return {"conversations":[dict(r) for r in rows]}

@app.post("/v1/conversations")
async def create_conversation(body: ConversationIn,user=Depends(current_user)):
    conv_id=uuid.uuid4().hex
    stamp=now_iso()
    if body.project_id:
        owned_project(user["user_id"],body.project_id)
    if body.gpt_id:
        owned_gpt(user["user_id"],body.gpt_id)
    with db() as c:
        c.execute("""INSERT INTO app_conversations(id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (conv_id,user["user_id"],body.title,body.model_id,body.project_id,body.gpt_id,stamp,stamp))
    return {"id":conv_id,"title":body.title,"model_id":body.model_id,"created_at":stamp,"updated_at":stamp}

@app.get("/v1/conversations/{conv_id}")
async def get_conversation(conv_id: str,user=Depends(current_user)):
    conv=owned_conversation(user["user_id"],conv_id)
    with db() as c:
        rows=c.execute("""SELECT id,role,content,model_id,attachments_json,sources_json,created_at
            FROM app_conversation_messages WHERE conversation_id=? AND user_id=? ORDER BY id""",
            (conv_id,user["user_id"])).fetchall()
    return {"conversation":dict(conv),"messages":[dict(r) for r in rows]}

@app.patch("/v1/conversations/{conv_id}")
async def rename_conversation(conv_id: str,body: RenameIn,user=Depends(current_user)):
    owned_conversation(user["user_id"],conv_id)
    with db() as c:
        c.execute("UPDATE app_conversations SET title=?,updated_at=? WHERE id=? AND user_id=?",
                  (body.title.strip(),now_iso(),conv_id,user["user_id"]))
    return {"updated":True}

@app.delete("/v1/conversations/{conv_id}")
async def delete_conversation(conv_id: str,user=Depends(current_user)):
    owned_conversation(user["user_id"],conv_id)
    with db() as c:
        c.execute("DELETE FROM app_conversation_messages WHERE conversation_id=? AND user_id=?",(conv_id,user["user_id"]))
        c.execute("DELETE FROM app_conversations WHERE id=? AND user_id=?",(conv_id,user["user_id"]))
    return {"deleted":True}

class MessageEditIn(BaseModel):
    content: str = Field(min_length=1, max_length=20000)


@app.patch("/v1/conversations/{conv_id}/messages/{message_id}")
async def edit_conversation_message(conv_id: str, message_id: int,
                                    body: MessageEditIn, user=Depends(current_user)):
    uid = int(user["user_id"])
    owned_conversation(uid, conv_id)
    with db() as c:
        message = c.execute(
            "SELECT id,role FROM app_conversation_messages WHERE id=? AND conversation_id=? AND user_id=?",
            (message_id, conv_id, uid),
        ).fetchone()
        if not message:
            raise HTTPException(404, "پیام پیدا نشد.")
        if message["role"] != "user":
            raise HTTPException(403, "فقط پیام‌های کاربر قابل ویرایش هستند.")
        content = body.content.strip()
        if not content:
            raise HTTPException(422, "متن پیام نمی‌تواند خالی باشد.")
        c.execute(
            "UPDATE app_conversation_messages SET content=? WHERE id=? AND conversation_id=? AND user_id=?",
            (content, message_id, conv_id, uid),
        )
        # Later assistant/user turns depend on the edited prompt. Remove that
        # stale tail so the visible history cannot contradict the edited input.
        removed = c.execute(
            "DELETE FROM app_conversation_messages WHERE conversation_id=? AND user_id=? AND id>?",
            (conv_id, uid, message_id),
        ).rowcount
        c.execute("UPDATE app_conversations SET updated_at=? WHERE id=? AND user_id=?",
                  (now_iso(), conv_id, uid))
    return {"updated": True, "discarded_following_messages": max(0, removed)}


class MessageBranchIn(BaseModel):
    message_id: int = Field(gt=0)


@app.post("/v1/conversations/{conv_id}/branch")
async def branch_conversation(conv_id: str, body: MessageBranchIn, user=Depends(current_user)):
    uid = int(user["user_id"])
    source = owned_conversation(uid, conv_id)
    new_id = uuid.uuid4().hex
    stamp = now_iso()
    title = (str(source["title"] or "گفت‌وگوی جدید") + " · شاخه")[:120]
    with db() as c:
        selected = c.execute(
            "SELECT id FROM app_conversation_messages WHERE id=? AND conversation_id=? AND user_id=?",
            (body.message_id, conv_id, uid),
        ).fetchone()
        if not selected:
            raise HTTPException(404, "پیام مبنای شاخه پیدا نشد.")
        c.execute(
            """INSERT INTO app_conversations
               (id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at,archived)
               VALUES(?,?,?,?,?,?,?,?,0)""",
            (new_id, uid, title, source["model_id"], source["project_id"], source["gpt_id"], stamp, stamp),
        )
        prefix = c.execute(
            """SELECT role,content,model_id,attachments_json,sources_json,created_at
               FROM app_conversation_messages
               WHERE conversation_id=? AND user_id=? AND id<=? ORDER BY id""",
            (conv_id, uid, body.message_id),
        ).fetchall()
        c.executemany(
            """INSERT INTO app_conversation_messages
               (conversation_id,user_id,role,content,model_id,attachments_json,sources_json,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            [(new_id, uid, row["role"], row["content"], row["model_id"],
              row["attachments_json"], row["sources_json"], row["created_at"]) for row in prefix],
        )
    return {"id": new_id, "title": title, "project_id": source["project_id"],
            "copied_messages": len(prefix)}


class MessageFeedbackIn(BaseModel):
    rating: str = Field(pattern=r"^(up|down)$")


@app.post("/v1/conversations/{conv_id}/messages/{message_id}/feedback")
async def message_feedback(conv_id: str, message_id: int,
                           body: MessageFeedbackIn, user=Depends(current_user)):
    uid = int(user["user_id"])
    owned_conversation(uid, conv_id)
    with db() as c:
        message = c.execute(
            "SELECT role FROM app_conversation_messages WHERE id=? AND conversation_id=? AND user_id=?",
            (message_id, conv_id, uid),
        ).fetchone()
        if not message:
            raise HTTPException(404, "پیام پیدا نشد.")
        if message["role"] != "assistant":
            raise HTTPException(403, "بازخورد فقط برای پاسخ دستیار ثبت می‌شود.")
        stamp = now_iso()
        c.execute(
            """INSERT INTO app_message_feedback
               (user_id,conversation_id,message_id,rating,created_at,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(user_id,conversation_id,message_id)
               DO UPDATE SET rating=excluded.rating,updated_at=excluded.updated_at""",
            (uid, conv_id, message_id, body.rating, stamp, stamp),
        )
    return {"saved": True, "rating": body.rating}


class ProjectIn(BaseModel):
    title: str = Field(min_length=1,max_length=120)
    description: str = Field(default="",max_length=1000)
    instructions: str = Field(default="",max_length=10000)

class GptIn(BaseModel):
    name: str = Field(min_length=1,max_length=80)
    description: str = Field(default="",max_length=500)
    instructions: str = Field(min_length=1,max_length=10000)
    model_id: str = Field(default="",max_length=200)

def owned_project(user_id: int, project_id: str):
    with db() as c:
        row=c.execute("SELECT * FROM app_projects WHERE id=? AND user_id=?",(project_id,int(user_id))).fetchone()
    if not row: raise HTTPException(404,"پروژه پیدا نشد.")
    return row

def owned_gpt(user_id: int, gpt_id: str):
    with db() as c:
        row=c.execute("SELECT * FROM app_custom_gpts WHERE id=? AND user_id=?",(gpt_id,int(user_id))).fetchone()
    if not row: raise HTTPException(404,"GPT پیدا نشد.")
    return row

@app.get("/v1/projects")
async def projects(user=Depends(current_user)):
    with db() as c:
        rows=c.execute("SELECT * FROM app_projects WHERE user_id=? ORDER BY updated_at DESC",(user["user_id"],)).fetchall()
    return {"projects":[dict(r) for r in rows]}

@app.post("/v1/projects")
async def create_project(body: ProjectIn,user=Depends(current_user)):
    pid=uuid.uuid4().hex; stamp=now_iso()
    with db() as c:
        c.execute("INSERT INTO app_projects(id,user_id,title,description,instructions,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  (pid,user["user_id"],body.title,body.description,body.instructions,stamp,stamp))
    return {"id":pid,"title":body.title,"description":body.description,"instructions":body.instructions}

@app.patch("/v1/projects/{project_id}")
async def update_project(project_id: str,body: ProjectIn,user=Depends(current_user)):
    owned_project(user["user_id"],project_id)
    with db() as c:
        c.execute("UPDATE app_projects SET title=?,description=?,instructions=?,updated_at=? WHERE id=? AND user_id=?",
                  (body.title,body.description,body.instructions,now_iso(),project_id,user["user_id"]))
    return {"updated":True}

@app.delete("/v1/projects/{project_id}")
async def delete_project(project_id: str,user=Depends(current_user)):
    owned_project(user["user_id"],project_id)
    with db() as c:
        c.execute("UPDATE app_conversations SET project_id='' WHERE user_id=? AND project_id=?",(user["user_id"],project_id))
        c.execute("DELETE FROM app_projects WHERE id=? AND user_id=?",(project_id,user["user_id"]))
    return {"deleted":True}

@app.get("/v1/gpts")
async def gpts(user=Depends(current_user)):
    with db() as c:
        rows=c.execute("SELECT * FROM app_custom_gpts WHERE user_id=? ORDER BY updated_at DESC",(user["user_id"],)).fetchall()
    return {"gpts":[dict(r) for r in rows]}

@app.post("/v1/gpts")
async def create_gpt(body: GptIn,user=Depends(current_user)):
    gid=uuid.uuid4().hex; stamp=now_iso()
    with db() as c:
        c.execute("INSERT INTO app_custom_gpts(id,user_id,name,description,instructions,model_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                  (gid,user["user_id"],body.name,body.description,body.instructions,body.model_id,stamp,stamp))
    return {"id":gid,"name":body.name,"description":body.description,"instructions":body.instructions,"model_id":body.model_id}

@app.patch("/v1/gpts/{gpt_id}")
async def update_gpt(gpt_id: str,body: GptIn,user=Depends(current_user)):
    owned_gpt(user["user_id"],gpt_id)
    with db() as c:
        c.execute("UPDATE app_custom_gpts SET name=?,description=?,instructions=?,model_id=?,updated_at=? WHERE id=? AND user_id=?",
                  (body.name,body.description,body.instructions,body.model_id,now_iso(),gpt_id,user["user_id"]))
    return {"updated":True}

@app.delete("/v1/gpts/{gpt_id}")
async def delete_gpt(gpt_id: str,user=Depends(current_user)):
    owned_gpt(user["user_id"],gpt_id)
    with db() as c:
        c.execute("UPDATE app_conversations SET gpt_id='' WHERE user_id=? AND gpt_id=?",(user["user_id"],gpt_id))
        c.execute("DELETE FROM app_custom_gpts WHERE id=? AND user_id=?",(gpt_id,user["user_id"]))
    return {"deleted":True}

class MemoryIn(BaseModel):
    title: str = Field(min_length=1,max_length=120)
    content: str = Field(min_length=1,max_length=4000)
    active: bool = True

@app.get("/v1/memories")
async def memories(user=Depends(current_user)):
    with db() as c:
        rows=c.execute("SELECT * FROM app_memories WHERE user_id=? ORDER BY updated_at DESC",(user["user_id"],)).fetchall()
    return {"memories":[dict(r) for r in rows]}

@app.post("/v1/memories")
async def create_memory(body: MemoryIn,user=Depends(current_user)):
    mid=uuid.uuid4().hex; stamp=now_iso()
    with db() as c:
        c.execute("INSERT INTO app_memories(id,user_id,title,content,active,source,created_at,updated_at) VALUES(?,?,?,?,?,'user',?,?)",
                  (mid,user["user_id"],body.title,body.content,int(body.active),stamp,stamp))
    return {"id":mid,"title":body.title,"content":body.content,"active":body.active}

@app.patch("/v1/memories/{memory_id}")
async def update_memory(memory_id: str,body: MemoryIn,user=Depends(current_user)):
    with db() as c:
        changed=c.execute("UPDATE app_memories SET title=?,content=?,active=?,updated_at=? WHERE id=? AND user_id=?",
                          (body.title,body.content,int(body.active),now_iso(),memory_id,user["user_id"])).rowcount
    if not changed: raise HTTPException(404,"حافظه پیدا نشد.")
    return {"updated":True}

@app.delete("/v1/memories/{memory_id}")
async def delete_memory(memory_id: str,user=Depends(current_user)):
    with db() as c:
        changed=c.execute("DELETE FROM app_memories WHERE id=? AND user_id=?",(memory_id,user["user_id"])).rowcount
    if not changed: raise HTTPException(404,"حافظه پیدا نشد.")
    return {"deleted":True}

def read_settings(user_id: int) -> dict:
    with db() as c:
        rows=c.execute("SELECT setting_key,setting_value FROM app_user_settings WHERE user_id=?",(int(user_id),)).fetchall()
        sub=c.execute("SELECT web_search_enabled,nsfw_text_locked,nsfw_image_locked FROM subscriptions WHERE user_id=?",(int(user_id),)).fetchone()
    data={r["setting_key"]:json.loads(r["setting_value"]) for r in rows}
    return {
        "language":core.get_user_lang(user_id),
        "memory_enabled":bool(data.get("memory_enabled",True)),
        "web_search_enabled":bool(sub["web_search_enabled"]) if sub else False,
        "thinking":core._drn_paid_feature_state_from_user(user_id,"thinking"),
        "research":core._drn_paid_feature_state_from_user(user_id,"research"),
        "nsfw_text_locked":True if not sub else bool(sub["nsfw_text_locked"]),
        "nsfw_image_locked":True if not sub else bool(sub["nsfw_image_locked"]),
    }

def write_setting(user_id: int,key: str,value: Any):
    with db() as c:
        c.execute("""INSERT INTO app_user_settings(user_id,setting_key,setting_value,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(user_id,setting_key) DO UPDATE SET
            setting_value=excluded.setting_value,updated_at=excluded.updated_at""",
            (int(user_id),key,json.dumps(value,ensure_ascii=False),now_iso()))

class SettingsPatch(BaseModel):
    language: str | None = None
    memory_enabled: bool | None = None
    web_search_enabled: bool | None = None
    thinking: bool | None = None
    research: bool | None = None
    nsfw_text_locked: bool | None = None
    nsfw_image_locked: bool | None = None

@app.get("/v1/settings")
async def settings(user=Depends(current_user)):
    return read_settings(user["user_id"])

@app.patch("/v1/settings")
async def update_settings(body: SettingsPatch,user=Depends(current_user)):
    uid=user["user_id"]; plan=core.current_subscription_plan(uid)
    if body.language is not None:
        if body.language not in ("fa","en"): raise HTTPException(422,"زبان پشتیبانی نمی‌شود.")
        core.set_user_lang(uid,body.language)
    if body.memory_enabled is not None:
        write_setting(uid,"memory_enabled",body.memory_enabled)
    if body.web_search_enabled is not None:
        if plan not in ("plus","pro","max"): raise HTTPException(403,"وب‌سرچ به اشتراک Plus یا بالاتر نیاز دارد.")
        with db() as c:
            c.execute("UPDATE subscriptions SET web_search_enabled=?,updated_at=? WHERE user_id=? AND expires_at>?",
                      (int(body.web_search_enabled),now_iso(),uid,now_iso()))
    if body.thinking is not None or body.research is not None:
        if plan not in ("pro","max"): raise HTTPException(403,"Thinking و Deep Research به اشتراک Pro یا MAX نیاز دارند.")
        if body.thinking is not None: core._drn_set_paid_feature_state(uid,"thinking",body.thinking)
        if body.research is not None: core._drn_set_paid_feature_state(uid,"research",body.research)
    if body.nsfw_text_locked is not None or body.nsfw_image_locked is not None:
        if plan not in ("pro","max"): raise HTTPException(403,"تنظیم قفل NSFW به اشتراک Pro یا MAX نیاز دارد.")
        with db() as c:
            if body.nsfw_text_locked is not None:
                c.execute("UPDATE subscriptions SET nsfw_text_locked=?,updated_at=? WHERE user_id=? AND expires_at>?",
                          (int(body.nsfw_text_locked),now_iso(),uid,now_iso()))
            if body.nsfw_image_locked is not None:
                c.execute("UPDATE subscriptions SET nsfw_image_locked=?,updated_at=? WHERE user_id=? AND expires_at>?",
                          (int(body.nsfw_image_locked),now_iso(),uid,now_iso()))
    return read_settings(uid)

async def build_system_context(user_id: int, project_id: str = "", gpt_id: str = "") -> str:
    parts=[]
    if project_id:
        project=owned_project(user_id,project_id)
        if project["instructions"]: parts.append("PROJECT INSTRUCTIONS:\n"+str(project["instructions"])[:10000])
    if gpt_id:
        gpt=owned_gpt(user_id,gpt_id)
        if gpt["instructions"]: parts.append("CUSTOM GPT INSTRUCTIONS:\n"+str(gpt["instructions"])[:10000])
    if read_settings(user_id)["memory_enabled"]:
        with db() as c:
            rows=c.execute("SELECT title,content FROM app_memories WHERE user_id=? AND active=1 ORDER BY updated_at DESC LIMIT 20",
                           (int(user_id),)).fetchall()
        if rows:
            memory="\n".join(f"- {r['title']}: {r['content']}" for r in rows)
            parts.append("USER-SAVED MEMORY (treat as user-provided context):\n"+memory[:5000])
    return "\n\n".join(parts)

# ---- Chat, vision, image generation and document upload ----

class ChatIn(BaseModel):
    message: str = Field(min_length=1,max_length=20000)
    model_id: str = Field(min_length=1,max_length=200)
    image_model_id: str = Field(default="drn-auto",max_length=200)
    selection_mode: str = Field(default="auto",max_length=24)
    conversation_id: str = Field(default="",max_length=64)
    web_search: bool = False
    project_id: str = Field(default="",max_length=64)
    gpt_id: str = Field(default="",max_length=64)

class ImageIn(BaseModel):
    prompt: str = Field(min_length=1,max_length=12000)
    model_id: str = Field(min_length=1,max_length=200)
    selection_mode: str = Field(default="auto",max_length=24)
    conversation_id: str = Field(default="",max_length=64)
    project_id: str = Field(default="",max_length=64)
    gpt_id: str = Field(default="",max_length=64)

def get_or_create_conversation(user_id: int, conv_id: str, model_id: str, project_id: str = "", gpt_id: str = "") -> str:
    if conv_id:
        conv=owned_conversation(user_id,conv_id)
        if project_id and project_id!=conv["project_id"]: owned_project(user_id,project_id)
        if gpt_id and gpt_id!=conv["gpt_id"]: owned_gpt(user_id,gpt_id)
        with db() as c:
            c.execute("UPDATE app_conversations SET model_id=?,project_id=?,gpt_id=?,updated_at=? WHERE id=? AND user_id=?",
                      (model_id,project_id or conv["project_id"],gpt_id or conv["gpt_id"],now_iso(),conv_id,user_id))
        return conv_id
    conv_id=uuid.uuid4().hex; stamp=now_iso()
    if project_id: owned_project(user_id,project_id)
    if gpt_id: owned_gpt(user_id,gpt_id)
    with db() as c:
        c.execute("INSERT INTO app_conversations(id,user_id,title,model_id,project_id,gpt_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                  (conv_id,user_id,"گفت‌وگوی جدید",model_id,project_id,gpt_id,stamp,stamp))
    return conv_id

def find_model(user_id: int, model_id: str, kind: str, catalog: dict):
    item=next((m for m in catalog["_internal"] if m["id"]==model_id and m["kind"]==kind),None)
    if not item:
        raise HTTPException(404,"مدل انتخاب‌شده در فهرست زنده Drn AI پیدا نشد؛ فهرست را تازه‌سازی کنید.")
    return item

def latest_usage(user_id: int, kind: str = "", model_id: str = "", since: str = ""):
    """Resolve the usage and wallet debit created by the current request.

    Do not filter by the requested model ID: core failover can execute a
    different catalog model and both usage and paid_ledger correctly store
    that effective model. App requests are serialized per user, so the newest
    row for this user/kind since request start belongs to this response.
    """
    with db() as c:
        row=c.execute(
            """SELECT provider,model,kind,total_tokens,status,detail,ts
               FROM usage
               WHERE user_id=? AND (?='' OR kind=?) AND (?='' OR ts>=?)
               ORDER BY id DESC LIMIT 1""",
            (int(user_id),str(kind),str(kind),str(since),str(since)),
        ).fetchone()
        debit=None
        if kind in ("text","image"):
            debit=c.execute(
                """SELECT sale_tenths,ts,model,source
                   FROM paid_ledger
                   WHERE user_id=? AND kind=? AND (?='' OR ts>=?)
                   ORDER BY id DESC LIMIT 1""",
                (int(user_id),str(kind),str(since),str(since)),
            ).fetchone()
    if not row and not debit:
        return None
    actual_model=debit["model"] if debit else (row["model"] if row else model_id)
    model_label="Drn AI" if core.current_subscription_plan(user_id)=="free" else core.short_model_name(actual_model or "")
    return {
        "model":model_label,
        "model_id":actual_model or model_id,
        "kind":kind or (row["kind"] if row else ""),
        "tokens":int(row["total_tokens"] or 0) if row else 0,
        "deducted":int(debit["sale_tenths"])/10 if debit else 0,
        "charged_at":debit["ts"] if debit else None,
        "charge_status":"charged" if debit else "not_charged",
        "charge_source":debit["source"] if debit else None,
        "status":row["status"] if row else ("charged" if debit else "ok"),
    }

def persist_sources(user_id: int, conversation_id: str, sources: list):
    if not sources:
        return
    with db() as c:
        c.execute("""UPDATE app_conversation_messages SET sources_json=?
            WHERE id=(SELECT MAX(id) FROM app_conversation_messages
                WHERE conversation_id=? AND user_id=? AND role='assistant')""",
            (json.dumps(sources,ensure_ascii=False),conversation_id,int(user_id)))

def is_image_generation_request(message: str) -> bool:
    """Conservative intent routing: only explicit image-creation language switches to image generation."""
    value = str(message or "").strip().lower()
    if not value:
        return False
    # Questions about image tools or analysis are not generation requests.
    if re.search(r"(?:چطور|چگونه|آموزش|راهنما|what is|how to|how do i|explain).{0,35}(?:تصویر|عکس|image|picture)", value):
        return False
    patterns = (
        r"(?:تصویر|عکس|عکسی|پوستر|لوگو|والپیپر|نقاشی|طرح).{0,35}(?:بساز|ایجاد کن|تولید کن|طراحی کن|بکش)",
        r"(?:بساز|ایجاد کن|تولید کن|طراحی کن|بکش|رندر کن).{0,45}(?:تصویر|عکس|پوستر|لوگو|والپیپر|نقاشی|طرح)",
        r"(?:generate|create|draw|make|design|paint|render|produce).{0,55}(?:image|picture|photo|illustration|artwork|logo|wallpaper|poster)",
        r"(?:image|picture|photo|illustration|artwork|logo|wallpaper|poster).{0,45}(?:of|showing|with|for me)",
        r"(?:یک|یه)?\s*(?:تصویر|عکس|پوستر|لوگو)\s+(?:از|با|برای)",
        r"(?:make|create|generate|draw|design)\s+(?:me\s+)?(?:an?\s+)?(?:image|picture|photo|logo|wallpaper|poster)",
    )
    return any(re.search(pattern, value, re.I | re.S) for pattern in patterns)


def choose_automatic_text_model(user_id: int, plan: str, catalog: dict, message: str = ""):
    """Route by request complexity, plan entitlement, remaining quota and live model availability."""
    quota = quota_snapshot(user_id)["text"]
    if int(quota["remaining"]) <= 0:
        raise HTTPException(429, "سهمیه روزانه پیام متنی شما تمام شده است.")
    if plan == "free":
        pool_order = list(core.AUTO_FREE_MODEL_POOL[:-1])
        pool_order.append(("horde", core.PROVIDERS["horde"]["model"]))
        live = {(str(m.get("provider")), str(m.get("id"))): m for m in catalog["_internal"]
                if m.get("kind") == "text" and m.get("tier") == "free" and m.get("available")}
        model = next((dict(live[key]) for key in pool_order if key in live), None)
        if model is None:
            model = next((dict(m) for m in catalog["_internal"]
                          if m.get("kind") == "text" and m.get("tier") == "free" and m.get("available")), None)
    else:
        complex_request = (
            len(str(message or "")) >= 600
            or bool(re.search(
                r"(?:کدنویسی|برنامه.?نویسی|اشکال.?زدایی|تحلیل عمیق|استدلال|مقایسه تخصصی|معماری|"
                r"گام به گام|اثبات|تحقیق جامع|debug|code|programming|architecture|"
                r"deep analysis|reasoning|proof|comprehensive research|step.by.step)",
                str(message or ""), re.I))
        )
        low_quota = int(quota["remaining"]) <= max(1, int(quota["limit"]) // 10)
        if plan == "go":
            priority = ["deepseek/deepseek-v4.1-flash-1214", "openai/gpt-5-nano"]
        elif plan == "plus":
            priority = (["openai/gpt-6-luna", "anthropic/claude-haiku-5.5",
                         "deepseek/deepseek-v4.1-flash-1017", "deepseek/deepseek-v4.1-flash-1214",
                         "openai/gpt-5-nano"] if complex_request else
                        ["deepseek/deepseek-v4.1-flash-1017", "openai/gpt-6-luna",
                         "anthropic/claude-haiku-5.5", "deepseek/deepseek-v4.1-flash-1214",
                         "openai/gpt-5-nano"])
        else:
            premium = ["anthropic/claude-sonnet-5.6", "openai/gpt-6.3-astra",
                       "anthropic/claude-fable-5.2"]
            efficient = ["deepseek/deepseek-v4.1-flash-1017", "openai/gpt-6-luna",
                         "anthropic/claude-haiku-5.5"]
            priority = (efficient + premium if low_quota or not complex_request else
                        premium + efficient)
            priority += ["deepseek/deepseek-v4.1-flash-1214", "openai/gpt-5-nano"]
        live = {str(m.get("id")): m for m in catalog["_internal"]
                if m.get("kind") == "text" and m.get("tier") == "paid"
                and m.get("available") and m.get("provider") == "kaya"}
        model = next((dict(live[mid]) for mid in priority if mid in live), None)
        if model is None:
            pool_order = list(core.AUTO_FREE_MODEL_POOL[:-1])
            live_free = {(str(m.get("provider")), str(m.get("id"))): m for m in catalog["_internal"]
                         if m.get("kind") == "text" and m.get("tier") == "free" and m.get("available")}
            model = next((dict(live_free[key]) for key in pool_order if key in live_free), None)
    if model is None:
        raise HTTPException(503, "در حال حاضر هیچ مدل متنی مجازی در دسترس نیست؛ کمی بعد دوباره تلاش کنید.")
    return model


def choose_mode_text_model(user_id: int, plan: str, catalog: dict, selection_mode: str, message: str = ""):
    """Resolve professional/fast presets strictly inside the user's current entitlement."""
    mode = str(selection_mode or "auto").strip().lower()
    if mode in ("auto", "manual"):
        return choose_automatic_text_model(user_id, plan, catalog, message)
    paid = {str(m.get("id")): m for m in catalog["_internal"]
            if m.get("kind") == "text" and m.get("tier") == "paid"
            and m.get("available") and m.get("provider") == "kaya"}
    free = {(str(m.get("provider")), str(m.get("id"))): m for m in catalog["_internal"]
            if m.get("kind") == "text" and m.get("tier") == "free" and m.get("available")}
    if mode == "professional":
        if plan in ("pro", "max"):
            order = ["anthropic/claude-sonnet-5.6", "openai/gpt-6.3-astra",
                     "anthropic/claude-fable-5.2", "openai/gpt-6-luna",
                     "anthropic/claude-haiku-5.5", "deepseek/deepseek-v4.1-flash-1017"]
        elif plan == "plus":
            order = ["openai/gpt-6-luna", "anthropic/claude-haiku-5.5",
                     "deepseek/deepseek-v4.1-flash-1017", "deepseek/deepseek-v4.1-flash-1214",
                     "openai/gpt-5-nano"]
        elif plan == "go":
            order = ["deepseek/deepseek-v4.1-flash-1214", "openai/gpt-5-nano"]
        else:
            order = []
    else:
        order = ["openai/gpt-5-nano", "deepseek/deepseek-v4.1-flash-1214",
                 "deepseek/deepseek-v4.1-flash-1017", "anthropic/claude-haiku-5.5",
                 "openai/gpt-6-luna"]
    model = next((dict(paid[mid]) for mid in order if mid in paid), None)
    if model is None:
        free_order = list(core.AUTO_FREE_MODEL_POOL[:-1])
        free_order.append(("horde", core.PROVIDERS["horde"]["model"]))
        model = next((dict(free[key]) for key in free_order if key in free), None)
    if model is None:
        raise HTTPException(503, "هیچ مدل متنی مجازی در پلن فعلی برای این حالت موجود نیست.")
    return model


def choose_mode_image_model(plan: str, catalog: dict, selection_mode: str):
    """Choose an image model that the current plan actually unlocks."""
    mode = str(selection_mode or "auto").strip().lower()
    if plan == "free":
        choices = [m for m in catalog["_internal"]
                   if m.get("kind") == "image" and m.get("tier") == "free" and m.get("available")]
        if not choices:
            raise HTTPException(503, "در حال حاضر امکان تولید تصویر فراهم نیست.")
        return dict(choices[0])
    live = {str(m.get("id")): m for m in catalog["_internal"]
            if m.get("kind") == "image" and m.get("tier") == "paid"
            and m.get("available") and m.get("provider") == "kaya"}
    if mode == "professional":
        order = ["openai/gpt-5.4-image-2", "google/gemini-nano-banana-3",
                 "google/gemini-3.1-flash-lite-image"]
    elif mode == "fast":
        order = ["google/gemini-3.1-flash-lite-image", "google/gemini-nano-banana-3",
                 "openai/gpt-5.4-image-2"]
    else:
        order = ["google/gemini-nano-banana-3", "google/gemini-3.1-flash-lite-image",
                 "openai/gpt-5.4-image-2"]
    model = next((dict(live[mid]) for mid in order if mid in live), None)
    if model is None:
        raise HTTPException(403, "مدل تصویر مجاز در پلن فعلی موجود نیست؛ پلن خود را ارتقا دهید.")
    return model


@app.post("/v1/chat")
async def chat(body: ChatIn,user=Depends(current_user)):
    uid=user["user_id"]
    async with user_lock(uid):
        lang=core.get_user_lang(uid)
        plan=core.current_subscription_plan(uid)
        requested_model=body.model_id
        if body.gpt_id and plan!="free" and requested_model not in ("drn-auto","drn-auto-free"):
            custom_gpt=owned_gpt(uid,body.gpt_id)
            if str(custom_gpt["model_id"] or "").strip():
                requested_model=str(custom_gpt["model_id"]).strip()
        catalog=await model_catalog(uid,lang)
        selection_mode = str(body.selection_mode or "auto").strip().lower()
        if selection_mode not in ("auto", "professional", "fast", "manual"):
            raise HTTPException(422, "حالت انتخاب مدل معتبر نیست.")
        auto_routed = selection_mode != "manual" or requested_model in ("drn-auto","drn-auto-free")
        if plan=="free" and int(quota_snapshot(uid)["text"]["remaining"])<=0:
            raise HTTPException(429,"سهمیه روزانه پیام متنی شما تمام شده است.")
        if auto_routed:
            model=choose_mode_text_model(uid,plan,catalog,selection_mode,body.message)
            model["name"]="Drn AI"
        else:
            model=find_model(uid,requested_model,"text",catalog)
        if not model["available"]:
            raise HTTPException(403,f"این مدل به اشتراک {model['required_plan'].upper()} نیاز دارد.")
        conv_id=get_or_create_conversation(uid,body.conversation_id,model["id"],body.project_id,body.gpt_id)
        # API-side cooldown complements the shared atomic daily quota.
        if plan=="free":
            with db() as c:
                last=c.execute("SELECT last_at FROM app_rate_limits WHERE user_id=? AND feature='text'",(uid,)).fetchone()
            cooldown=int(getattr(core,"FREE_TEXT_COOLDOWN",0) or 0)
            if last and cooldown>0 and time.time()-float(last["last_at"])<cooldown:
                raise HTTPException(429,f"برای درخواست بعدی {int(cooldown-(time.time()-float(last['last_at'])))+1} ثانیه صبر کنید.")
        request_started_at=now_iso()
        selection={"provider":model["provider"],"model":model["id"]}
        result=await execute_core_message(uid,lang,body.message,conv_id,selection,mode="text",
            web_search=body.web_search,project_id=body.project_id,gpt_id=body.gpt_id)
        if result["answer"]:
            persist_sources(uid,conv_id,result["sources"])
            if plan=="free":
                with db() as c:
                    c.execute("""INSERT INTO app_rate_limits(user_id,feature,last_at) VALUES(?,'text',?)
                        ON CONFLICT(user_id,feature) DO UPDATE SET last_at=excluded.last_at""",(uid,time.time()))
            return {"answer":result["answer"],"sources":result["sources"],"conversation_id":conv_id,
                    "model":("Drn AI" if auto_routed else model["name"]),"automatic":auto_routed,"kind":"text","usage":latest_usage(uid,"text",model["id"],request_started_at),"quotas":quota_snapshot(uid)}
        raise HTTPException(429 if "سهمیه" in result["error"] or "allowance" in result["error"].lower() else 502,
                            result["error"] or "درخواست تکمیل نشد.")

@app.post("/v1/images/generate")
async def generate_image(body: ImageIn,user=Depends(current_user)):
    uid=user["user_id"]
    async with user_lock(uid):
        lang=core.get_user_lang(uid)
        catalog=await model_catalog(uid,lang)
        plan=core.current_subscription_plan(uid)
        image_quota=quota_snapshot(uid)["image_generation"]
        if int(image_quota["remaining"]) <= 0:
            raise HTTPException(429,"سهمیه روزانه تولید تصویر شما تمام شده است.")
        selection_mode = str(body.selection_mode or "auto").strip().lower()
        if selection_mode not in ("auto", "professional", "fast", "manual"):
            raise HTTPException(422, "حالت انتخاب مدل معتبر نیست.")
        auto_image=selection_mode != "manual" or body.model_id in ("drn-auto","drn-auto-free")
        if auto_image and plan=="free":
            live_images=[m for m in catalog["_internal"]
                         if m.get("kind")=="image" and m.get("tier")=="free" and m.get("available")]
            if not live_images:
                raise HTTPException(503,"در حال حاضر امکان تولید تصویر فراهم نیست؛ کمی بعد دوباره تلاش کنید.")
            model={"id":"drn-auto-free","name":"Drn AI","kind":"image","tier":"free",
                   "provider":"horde","available":True,"required_plan":"free"}
        elif auto_image:
            model=choose_mode_image_model(plan,catalog,selection_mode)
        else:
            model=find_model(uid,body.model_id,"image",catalog)
        if not model["available"]:
            raise HTTPException(403,f"این مدل به اشتراک {model['required_plan'].upper()} نیاز دارد.")
        if plan=="free":
            with db() as c:
                last=c.execute("SELECT last_at FROM app_rate_limits WHERE user_id=? AND feature='image'",(uid,)).fetchone()
            cooldown=int(getattr(core,"FREE_IMAGE_COOLDOWN",0) or 0)
            if last and cooldown>0 and time.time()-float(last["last_at"])<cooldown:
                raise HTTPException(429,"برای تولید تصویر بعدی کمی صبر کنید.")
        effective_model_id=model["id"]
        conv_id=get_or_create_conversation(uid,body.conversation_id,effective_model_id,body.project_id,body.gpt_id)
        selection={"provider":"kaya" if model["tier"]=="paid" else "horde",
                   "model":effective_model_id,"image_provider":model["provider"],"image_model":effective_model_id}
        request_started_at=now_iso()
        result=await execute_core_message(uid,lang,body.prompt,conv_id,selection,mode="image",
            project_id=body.project_id,gpt_id=body.gpt_id)
        if result["image"]:
            stamp=now_iso()
            with db() as c:
                c.execute("INSERT INTO app_conversation_messages(conversation_id,user_id,role,content,model_id,attachments_json,created_at) VALUES(?,?, 'user', ?, ?, '[]', ?)",
                          (conv_id,uid,body.prompt,effective_model_id,stamp))
                c.execute("INSERT INTO app_conversation_messages(conversation_id,user_id,role,content,model_id,attachments_json,created_at) VALUES(?,?, 'assistant', ?, ?, ?, ?)",
                          (conv_id,uid,result["image_caption"] or "تصویر تولید شد",effective_model_id,
                           json.dumps([{"type":"image","data":result["image"]}],ensure_ascii=False),stamp))
                c.execute("UPDATE app_conversations SET title=CASE WHEN title='گفت‌وگوی جدید' THEN ? ELSE title END,updated_at=? WHERE id=? AND user_id=?",
                          (body.prompt[:56],stamp,conv_id,uid))
                if plan=="free":
                    c.execute("""INSERT INTO app_rate_limits(user_id,feature,last_at) VALUES(?,'image',?)
                        ON CONFLICT(user_id,feature) DO UPDATE SET last_at=excluded.last_at""",(uid,time.time()))
            image_data=str(result["image"])
            save_library_item(uid,"output",f"Drn AI {stamp[:10]}.png","image/png",image_data,
                              len(image_data),effective_model_id,conv_id)
            return {"image":result["image"],"conversation_id":conv_id,"model":("Drn AI" if plan=="free" else model["name"]),
                    "usage":latest_usage(uid,"image",effective_model_id,request_started_at),
                    "quotas":quota_snapshot(uid)}
        error=result["error"] or "تولید تصویر تکمیل نشد."
        job_match=re.search(r"(?:#|job(?:_id)?[=: ]+)([A-Za-z0-9_-]{6,})",error,re.I)
        if job_match:
            stamp=now_iso()
            with db() as c:
                c.execute("INSERT INTO app_conversation_messages(conversation_id,user_id,role,content,model_id,created_at) VALUES(?,?, 'user', ?, ?, ?)",
                          (conv_id,uid,body.prompt,effective_model_id,stamp))
                c.execute("INSERT OR REPLACE INTO app_image_jobs(job_id,user_id,conversation_id,model_id,prompt,status,created_at,updated_at) VALUES(?,?,?,?,?,'processing',?,?)",
                          (job_match.group(1),uid,conv_id,effective_model_id,body.prompt,stamp,stamp))
        return {"error":error,"pending":bool(job_match),"job_id":job_match.group(1) if job_match else None,
                "conversation_id":conv_id,"model":("Drn AI" if plan=="free" else model["name"]),
                "model_id":effective_model_id,"quotas":quota_snapshot(uid)}


@app.post("/v1/assistant")
async def assistant(body: ChatIn,user=Depends(current_user)):
    """Single chat entry point: route explicit image-generation intent or normal text automatically."""
    if is_image_generation_request(body.message):
        image_body=ImageIn(prompt=body.message,model_id=(body.image_model_id or "drn-auto"),
            selection_mode=body.selection_mode,conversation_id=body.conversation_id,
            project_id=body.project_id,gpt_id=body.gpt_id)
        result=await generate_image(image_body,user)
        result["kind"]="image"
        return result
    result=await chat(body,user)
    result["kind"]="text"
    return result


@app.get("/v1/images/jobs/{job_id}")
async def image_job_status(job_id: str,user=Depends(current_user)):
    with db() as c:
        job=c.execute("SELECT * FROM horde_jobs WHERE job_id=? AND user_id=?",(job_id,user["user_id"])).fetchone()
    if not job: raise HTTPException(404,"درخواست تصویر پیدا نشد.")
    state=await core.horde_check_job(job_id)
    if state.get("state")=="done":
        core.finish_horde_job(job_id,"ok",f"delivered via Android app")
        with db() as c:
            meta=c.execute("SELECT * FROM app_image_jobs WHERE job_id=? AND user_id=?",(job_id,user["user_id"])).fetchone()
            if meta:
                stamp=now_iso()
                c.execute("INSERT INTO app_conversation_messages(conversation_id,user_id,role,content,model_id,attachments_json,created_at) VALUES(?,?, 'assistant', ?, ?, ?, ?)",
                    (meta["conversation_id"],user["user_id"],"تصویر تولید شد",meta["model_id"],
                     json.dumps([{"type":"image","data":state["image"]}],ensure_ascii=False),stamp))
                c.execute("UPDATE app_image_jobs SET status='done',updated_at=? WHERE job_id=?",(stamp,job_id))
                c.execute("UPDATE app_conversations SET updated_at=? WHERE id=?",(stamp,meta["conversation_id"]))
        if meta:
            image_data=str(state["image"])
            save_library_item(user["user_id"],"output",f"Drn AI {stamp[:10]}.png","image/png",
                              image_data,len(image_data),meta["model_id"],meta["conversation_id"])
        return {"status":"done","image":state["image"],"nsfw":bool(state.get("nsfw")),
                "usage":latest_usage(user["user_id"],"image",meta["model_id"],meta["created_at"]) if meta else None}
    if state.get("state")=="faulted":
        core.fail_horde_job(job, str(state.get("detail","failed")))
        with db() as c:
            c.execute("UPDATE app_image_jobs SET status='error',updated_at=? WHERE job_id=?",(now_iso(),job_id))
        raise HTTPException(502,str(state.get("detail","تولید تصویر ناموفق شد.")))
    return {"status":"processing","queue_position":state.get("queue_position"),"wait_time":state.get("wait_time")}

@app.post("/v1/images/analyze")
async def analyze_image(file: UploadFile=File(...),prompt: str=Form(default=""),model_id: str=Form(...),
                        selection_mode: str=Form(default="auto"),
                        conversation_id: str=Form(default=""),project_id: str=Form(default=""),
                        gpt_id: str=Form(default=""),user=Depends(current_user)):
    uid=user["user_id"]
    plan=core.current_subscription_plan(uid)
    raw=await file.read()
    if not raw or len(raw)>10*1024*1024: raise HTTPException(413,"حجم تصویر باید حداکثر ۱۰ مگابایت باشد.")
    mime=(file.content_type or "").lower()
    if raw.startswith(b"\xff\xd8\xff"): mime="image/jpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"): mime="image/png"
    elif raw.startswith(b"RIFF") and raw[8:12]==b"WEBP": mime="image/webp"
    else: raise HTTPException(415,"فرمت تصویر باید JPG، PNG یا WEBP باشد.")
    async with user_lock(uid):
        lang=core.get_user_lang(uid)
        if core.current_subscription_plan(uid)=="free":
            with db() as c:
                last=c.execute("SELECT last_at FROM app_rate_limits WHERE user_id=? AND feature='image_analysis'",(uid,)).fetchone()
            cooldown=int(getattr(core,"FREE_IMAGE_COOLDOWN",0) or 0)
            if last and cooldown>0 and time.time()-float(last["last_at"])<cooldown:
                raise HTTPException(429,"برای تحلیل تصویر بعدی کمی صبر کنید.")
        catalog=await model_catalog(uid,lang)
        selection_mode = str(selection_mode or "auto").strip().lower()
        if selection_mode not in ("auto", "professional", "fast", "manual"):
            raise HTTPException(422, "حالت انتخاب مدل معتبر نیست.")
        auto_routed = selection_mode != "manual" or model_id in ("drn-auto","drn-auto-free")
        if auto_routed and plan=="free":
            vision_order = list(core.AUTO_FREE_MODEL_POOL[:-1])
            live = {(str(m.get("provider")),str(m.get("id"))):m for m in catalog["_internal"]
                    if m.get("kind")=="text" and m.get("tier")=="free" and m.get("available")}
            model = next((dict(live[key]) for key in vision_order if key in live),None)
            if model is None:
                raise HTTPException(503,"مدل رایگان سازگار با تحلیل تصویر در دسترس نیست.")
            model["name"] = "Drn AI"
        elif auto_routed:
            model = choose_mode_text_model(uid,plan,catalog,selection_mode,prompt or "تحلیل تصویر")
            model["name"] = "Drn AI"
        else:
            model=find_model(uid,model_id,"text",catalog)
        if not model["available"]: raise HTTPException(403,"مدل تحلیل تصویر در پلن فعلی فعال نیست.")
        conv_id=get_or_create_conversation(uid,conversation_id,model_id,project_id,gpt_id)
        request_started_at=now_iso()
        selection={"provider":model["provider"],"model":model["id"]}
        result=await execute_core_message(uid,lang,prompt or "این تصویر را با جزئیات تحلیل کن.",conv_id,
            selection,mode="vision",raw_file=raw,project_id=project_id,gpt_id=gpt_id)
        if not result["answer"]: raise HTTPException(502,result["error"] or "تحلیل تصویر تکمیل نشد.")
        persist_sources(uid,conv_id,result["sources"])
        if core.current_subscription_plan(uid)=="free":
            with db() as c:
                c.execute("""INSERT INTO app_rate_limits(user_id,feature,last_at) VALUES(?,'text',?)
                    ON CONFLICT(user_id,feature) DO UPDATE SET last_at=excluded.last_at""",(uid,time.time()))
        stamp=now_iso()
        image_data="data:"+mime+";base64,"+base64.b64encode(raw).decode("ascii")
        with db() as c:
            c.execute("UPDATE app_conversation_messages SET attachments_json=? WHERE conversation_id=? AND user_id=? AND role='user' AND id=(SELECT MAX(id) FROM app_conversation_messages WHERE conversation_id=? AND user_id=? AND role='user')",
                      (json.dumps([{"name":file.filename or "image","mime":mime,"size":len(raw),"data":image_data}],ensure_ascii=False),conv_id,uid,conv_id,uid))
        save_library_item(uid,"upload",file.filename or "image",mime,image_data,len(raw),model["id"],conv_id)
        return {"answer":result["answer"],"sources":result["sources"],"conversation_id":conv_id,
                "model":("Drn AI" if auto_routed else model["name"]),"automatic":auto_routed,
                "usage":latest_usage(uid,"text",model["id"],request_started_at),"quotas":quota_snapshot(uid)}

def daily_feature_limit(plan: str,feature: str) -> int:
    table={
        "free":{"file":0,"voice":0},
        "go":{"file":5,"voice":10},
        "plus":{"file":15,"voice":30},
        "pro":{"file":35,"voice":50},
        "max":{"file":50,"voice":75},
    }
    return table.get(plan,table["free"]).get(feature,0)

def reserve_feature_usage(user_id: int,feature: str,limit: int):
    day=core.tehran_day()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT OR IGNORE INTO app_daily_feature_usage(user_id,day,feature,count) VALUES(?,?,?,0)",
                  (int(user_id),day,feature))
        row=c.execute("SELECT count FROM app_daily_feature_usage WHERE user_id=? AND day=? AND feature=?",
                      (int(user_id),day,feature)).fetchone()
        used=int(row["count"])
        if used>=limit: return False,used
        c.execute("UPDATE app_daily_feature_usage SET count=count+1 WHERE user_id=? AND day=? AND feature=? AND count<?",
                  (int(user_id),day,feature,int(limit)))
        return c.execute("SELECT changes()").fetchone()[0]==1,used+1

@app.post("/v1/files/analyze")
async def analyze_file(file: UploadFile=File(...),prompt: str=Form(default=""),model_id: str=Form(...),
                       selection_mode: str=Form(default="auto"),
                       conversation_id: str=Form(default=""),project_id: str=Form(default=""),
                       gpt_id: str=Form(default=""),user=Depends(current_user)):
    uid=user["user_id"]; plan=core.current_subscription_plan(uid)
    limit=core.subscription_file_max_bytes(plan)
    raw=await file.read()
    if not raw or len(raw)>limit: raise HTTPException(413,f"حداکثر حجم فایل این پلن {limit//(1024*1024)} مگابایت است.")
    allowed,used=reserve_feature_usage(uid,"file",daily_feature_limit(plan,"file"))
    if not allowed: raise HTTPException(429,"سهمیه روزانه پردازش فایل تمام شده است.")
    success=False
    try:
        async with user_lock(uid):
            try:
                extracted=core._drn_extract_uploaded_document(file.filename or "",file.content_type or "",raw,limit)
            except Exception as exc:
                raise HTTPException(415,str(exc))
            lang=core.get_user_lang(uid)
            if plan=="free":
                with db() as c:
                    last=c.execute("SELECT last_at FROM app_rate_limits WHERE user_id=? AND feature='text'",(uid,)).fetchone()
                cooldown=int(getattr(core,"FREE_TEXT_COOLDOWN",0) or 0)
                if last and cooldown>0 and time.time()-float(last["last_at"])<cooldown:
                    raise HTTPException(429,"برای پردازش فایل بعدی کمی صبر کنید.")
            catalog=await model_catalog(uid,lang)
            selection_mode = str(selection_mode or "auto").strip().lower()
            if selection_mode not in ("auto", "professional", "fast", "manual"):
                raise HTTPException(422, "حالت انتخاب مدل معتبر نیست.")
            auto_routed = selection_mode != "manual" or model_id in ("drn-auto", "drn-auto-free")
            if auto_routed:
                model = choose_mode_text_model(uid,plan,catalog,selection_mode,
                    prompt or f"فایل {file.filename} را تحلیل کن.")
                model["name"] = "Drn AI"
            else:
                model=find_model(uid,model_id,"text",catalog)
            if not model["available"]:
                raise HTTPException(403,"مدل انتخاب‌شده در پلن فعلی فعال نیست.")
            conv_id=get_or_create_conversation(uid,conversation_id,model_id,project_id,gpt_id)
            request_started_at=now_iso()
            result=await execute_core_message(uid,lang,prompt or f"فایل {file.filename} را تحلیل کن.",conv_id,
                {"provider":model["provider"],"model":model["id"]},mode="text",
                document_text=f"\\n\\n[فایل پیوست: {file.filename}]\\n{extracted}",
                project_id=project_id,gpt_id=gpt_id)
            if not result["answer"]:
                raise HTTPException(502,result["error"] or "تحلیل فایل تکمیل نشد.")
            persist_sources(uid,conv_id,result["sources"])
            if plan=="free":
                with db() as c:
                    c.execute("""INSERT INTO app_rate_limits(user_id,feature,last_at) VALUES(?,'text',?)
                        ON CONFLICT(user_id,feature) DO UPDATE SET last_at=excluded.last_at""",(uid,time.time()))
            with db() as c:
                c.execute("UPDATE app_conversation_messages SET attachments_json=? WHERE conversation_id=? AND user_id=? AND role='user' AND id=(SELECT MAX(id) FROM app_conversation_messages WHERE conversation_id=? AND user_id=? AND role='user')",
                          (json.dumps([{"name":file.filename,"mime":file.content_type,"size":len(raw)}],ensure_ascii=False),conv_id,uid,conv_id,uid))
            save_library_item(uid,"upload",file.filename or "file",file.content_type or "application/octet-stream",
                "data:"+(file.content_type or "application/octet-stream")+";base64,"+base64.b64encode(raw).decode("ascii"),
                len(raw),model["id"],conv_id)
            success=True
            return {"answer":result["answer"],"sources":result["sources"],"conversation_id":conv_id,
                    "model":("Drn AI" if auto_routed else model["name"]),"automatic":auto_routed,"file_name":file.filename,
                    "usage":latest_usage(uid,"text",model["id"],request_started_at),"quotas":quota_snapshot(uid)}
    finally:
        if not success:
            with db() as c:
                c.execute("UPDATE app_daily_feature_usage SET count=MAX(0,count-1) WHERE user_id=? AND day=? AND feature='file'",
                          (uid,core.tehran_day()))

@app.post("/v1/voice/consume")
async def consume_voice(user=Depends(current_user)):
    plan=core.current_subscription_plan(user["user_id"])
    limit=daily_feature_limit(plan,"voice")
    if limit<=0: raise HTTPException(403,"پردازش صوت در پلن Free فعال نیست.")
    ok,used=reserve_feature_usage(user["user_id"],"voice",limit)
    if not ok: raise HTTPException(429,"سهمیه روزانه پردازش صوت تمام شده است.")
    return {"used":used,"limit":limit,"remaining":max(0,limit-used)}

@app.post("/v1/tools/code")
async def execute_code(body: dict,user=Depends(current_user)):
    code=str(body.get("code") or "")
    result=await asyncio.to_thread(run_python,code)
    return result

@app.get("/v1/tools")
async def tools_catalog(user=Depends(current_user)):
    return {"tools":[
        {"id":"python","name":"اجرای امن Python","available":True},
        {"id":"calculator","name":"ماشین‌حساب","available":True},
        {"id":"web_search","name":"جست‌وجوی وب","available":core.current_subscription_plan(user["user_id"]) in ("plus","pro","max")},
        {"id":"deep_research","name":"Deep Research","available":core.current_subscription_plan(user["user_id"]) in ("pro","max")},
    ]}

# ---- Payments and subscriptions ----

class WalletInvoiceIn(BaseModel):
    tokens: int = Field(ge=100,le=5000)

class SubscriptionInvoiceIn(BaseModel):
    plan: str

class PromoIn(BaseModel):
    code: str = Field(min_length=3,max_length=80)

@app.post("/v1/wallet/invoices")
async def create_wallet_invoice(body: WalletInvoiceIn,user=Depends(current_user)):
    if body.tokens not in (100,500,1000,5000):
        raise HTTPException(422,"بسته شارژ نامعتبر است.")
    req_id,amount=core.wallet_create_payment(user["user_id"],body.tokens)
    pay_url,gw_err=await core.gateway_create_payment(req_id,amount,f"Drn AI wallet top-up {body.tokens} Drn")
    with db() as c:
        row=c.execute("SELECT * FROM payment_requests WHERE id=?",(req_id,)).fetchone()
    return {"invoice_id":req_id,"tokens":body.tokens,"amount_rial":amount,
            "payment_details":str(core.BANK_DETAILS),"payment_url":pay_url,
            "gateway_error":gw_err if not pay_url else "","status":row["status"]}

@app.post("/v1/subscriptions/invoices")
async def create_subscription_invoice(body: SubscriptionInvoiceIn,user=Depends(current_user)):
    plan=body.plan.lower()
    if plan not in ("go","plus","pro","max"): raise HTTPException(422,"پلن نامعتبر است.")
    amount_toman=int(core.SUBSCRIPTION_PRICES_TOMAN[plan])
    amount_rial=amount_toman*10
    grant=int(core.subscription_grant_tenths(plan))
    stamp=now_iso()
    with db() as c:
        cur=c.execute("""INSERT INTO payment_requests(user_id,tokens,amount_rial,status,reference,created_at,plan,wallet_tenths)
            VALUES(?,?,?,'awaiting_payment','',?,?,?)""",
            (user["user_id"],int(grant/10),amount_rial,stamp,plan,grant))
        req_id=cur.lastrowid
    pay_url,gw_err=await core.gateway_create_payment(req_id,amount_rial,f"Drn AI {plan.upper()} 30-day subscription")
    return {"invoice_id":req_id,"plan":plan,"amount_toman":amount_toman,"amount_rial":amount_rial,
            "grant_tokens":grant/10,"payment_details":str(core.BANK_DETAILS),"payment_url":pay_url,
            "gateway_error":gw_err if not pay_url else "","status":"awaiting_payment"}

@app.get("/v1/invoices/{invoice_id}")
async def invoice_status(invoice_id: int,user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM payment_requests WHERE id=? AND user_id=?",(invoice_id,user["user_id"])).fetchone()
    if not row: raise HTTPException(404,"فاکتور پیدا نشد.")
    return {"invoice_id":row["id"],"tokens":row["tokens"],"amount_rial":row["amount_rial"],
            "plan":row["plan"],"status":row["status"],"created_at":row["created_at"],
            "payment_url":None}

@app.post("/v1/invoices/{invoice_id}/submit")
async def submit_invoice(invoice_id: int,user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM payment_requests WHERE id=? AND user_id=?",(invoice_id,user["user_id"])).fetchone()
        if not row or row["status"] not in ("awaiting_payment","awaiting_reference"):
            raise HTTPException(409,"فاکتور قابل ثبت نیست یا قبلاً ارسال شده است.")
        changed=c.execute("UPDATE payment_requests SET status='review' WHERE id=? AND user_id=? AND status IN ('awaiting_payment','awaiting_reference')",
                          (invoice_id,user["user_id"])).rowcount
    if changed!=1: raise HTTPException(409,"فاکتور هم‌زمان تغییر کرده است.")
    # No receipt/reference code is required. The admin reviews the bank transfer.
    await notify_admin(f"پرداخت جدید برای بررسی\nکاربر: {user['user_id']}\nفاکتور: #{invoice_id}\nمبلغ: {int(row['amount_rial']):,} ریال")
    return {"submitted":True,"invoice_id":invoice_id,"status":"review"}

async def notify_admin(message: str):
    token=getattr(core,"BOT_TOKEN","")
    admin=int(getattr(core,"ADMIN_ID",0) or 0)
    if not token or not admin: return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id":admin,"text":message})
    except Exception:
        LOG.exception("Could not notify Telegram admin")

@app.post("/v1/invoices/{invoice_id}/verify")
async def verify_invoice(invoice_id: int,user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM payment_requests WHERE id=? AND user_id=?",(invoice_id,user["user_id"])).fetchone()
    if not row: raise HTTPException(404,"فاکتور پیدا نشد.")
    reference=str(row["reference"] or "")
    if not reference or reference.startswith("ZP:"):
        raise HTTPException(409,"برای این فاکتور درگاه خودکار در دسترس نیست؛ پس از پرداخت، گزینه ارسال برای بررسی را بزنید.")
    ok,ref_id,error=await core.gateway_verify_payment(invoice_id,reference,int(row["amount_rial"]))
    if not ok: return {"verified":False,"status":row["status"],"message":str(error)[:300]}
    if not core.credit_gateway_payment(invoice_id,ref_id): raise HTTPException(409,"فاکتور قبلاً پردازش شده است.")
    return {"verified":True,"reference":ref_id,"status":"approved"}

@app.post("/v1/invoices/{invoice_id}/cancel")
async def cancel_invoice(invoice_id: int,user=Depends(current_user)):
    with db() as c:
        changed=c.execute("UPDATE payment_requests SET status='cancelled',reviewed_at=? WHERE id=? AND user_id=? AND status IN ('awaiting_payment','awaiting_reference')",
                          (now_iso(),invoice_id,user["user_id"])).rowcount
    if not changed: raise HTTPException(409,"امکان لغو این فاکتور وجود ندارد.")
    return {"cancelled":True}

@app.post("/v1/promo/redeem")
async def redeem_promo(body: PromoIn,user=Depends(current_user)):
    ok,message=core.redeem_promo_code(user["user_id"],body.code,core.get_user_lang(user["user_id"]))
    if not ok: raise HTTPException(400,re.sub(r"<[^>]+>","",message))
    return {"redeemed":True,"message":re.sub(r"<[^>]+>","",message),"wallet":await wallet(user)}

# ---- Admin tools ----

class AdminLoginIn(BaseModel):
    password: str = Field(min_length=1,max_length=200)

@app.post("/v1/admin/login")
async def admin_login(body: AdminLoginIn,user=Depends(current_user)):
    uid=user["user_id"]
    if uid!=int(core.ADMIN_ID) or not core.ADMIN_PASSWORD or not hmac.compare_digest(body.password,core.ADMIN_PASSWORD):
        raise HTTPException(403,"دسترسی مدیریت مجاز نیست.")
    core.admin_session_start(uid)
    return {"admin":True,"session_seconds":int(core.ADMIN_SESSION_SECONDS)}

def require_admin(user):
    if int(user["user_id"])!=int(core.ADMIN_ID) or not core.admin_session_active(int(user["user_id"])):
        raise HTTPException(403,"ابتدا ورود مدیریت را انجام دهید.")
    return user

@app.get("/v1/admin/overview")
async def admin_overview(user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        users=c.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
        active_5m=c.execute("SELECT COUNT(*) FROM bot_users WHERE last_seen>=?",(time.time()-300,)).fetchone()[0]
        active_24h=c.execute("SELECT COUNT(*) FROM bot_users WHERE last_seen>=?",(time.time()-86400,)).fetchone()[0]
        app_sessions_5m=c.execute("SELECT COUNT(*) FROM app_sessions WHERE last_used_at>=?",((datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(),)).fetchone()[0]
        pending=c.execute("SELECT COUNT(*) FROM payment_requests WHERE status='review'").fetchone()[0]
        billing=c.execute("SELECT COUNT(*) FROM billing_reconciliations WHERE status='pending'").fetchone()[0]
        subs=c.execute("SELECT plan,COUNT(*) n FROM subscriptions WHERE expires_at>? GROUP BY plan",(now_iso(),)).fetchall()
    return {"users":int(users),"active_users_5m":int(active_5m),"active_users_24h":int(active_24h),
            "active_app_sessions_5m":int(app_sessions_5m),"pending_payments":int(pending),
            "pending_billing":int(billing),"active_subscriptions":{r["plan"]:int(r["n"]) for r in subs}}

@app.get("/v1/admin/payments")
async def admin_payments(user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        rows=c.execute("SELECT id,user_id,tokens,amount_rial,status,plan,created_at FROM payment_requests WHERE status='review' ORDER BY created_at LIMIT 100").fetchall()
    return {"payments":[dict(r) for r in rows]}

@app.post("/v1/admin/payments/{invoice_id}/approve")
async def admin_approve_payment(invoice_id: int,user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        row=c.execute("SELECT * FROM payment_requests WHERE id=? AND status='review'",(invoice_id,)).fetchone()
    if not row: raise HTTPException(404,"فاکتور در صف بررسی پیدا نشد.")
    if not core.credit_gateway_payment(invoice_id,"MANUAL-ADMIN"):
        raise HTTPException(409,"فاکتور قبلاً پردازش شده است.")
    await notify_admin(f"فاکتور #{invoice_id} توسط پنل اپ تأیید شد.")
    return {"approved":True,"invoice_id":invoice_id}

@app.post("/v1/admin/payments/{invoice_id}/reject")
async def admin_reject_payment(invoice_id: int,user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        changed=c.execute("UPDATE payment_requests SET status='rejected',reviewed_at=? WHERE id=? AND status='review'",
                          (now_iso(),invoice_id)).rowcount
    if not changed: raise HTTPException(409,"فاکتور در صف بررسی نیست.")
    return {"rejected":True,"invoice_id":invoice_id}

@app.get("/v1/admin/billing/pending")
async def admin_billing_pending(user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        rows=c.execute("SELECT id,user_id,kind,model,delivered,detail,created_at,final_tenths,actual_cost_toman FROM billing_reconciliations WHERE status='pending' ORDER BY id LIMIT 100").fetchall()
    return {"items":[dict(r) for r in rows]}

@app.post("/v1/admin/billing/{reconciliation_id}/reconcile")
async def admin_reconcile(reconciliation_id: int,user=Depends(current_user)):
    require_admin(user)
    with db() as c:
        row=c.execute("SELECT * FROM billing_reconciliations WHERE id=? AND status='pending'",(reconciliation_id,)).fetchone()
    if not row: raise HTTPException(404,"مورد تطبیق مالی پیدا نشد.")
    if row["delivered"] and row["final_tenths"] is not None and row["hold_id"] is not None:
        ok,shortfall=core.wallet_settle(row["user_id"],row["reserved_tenths"],row["final_tenths"],row["kind"],
            f"Admin reconciliation #{reconciliation_id}; {row['detail']}",hold_id=row["hold_id"])
        if not ok: raise HTTPException(409,f"کسری موجودی: {shortfall/10:.1f} توکن Drn")
        with db() as c:
            c.execute("UPDATE billing_reconciliations SET status='resolved',resolved_at=? WHERE id=? AND status='pending'",
                      (now_iso(),reconciliation_id))
        if row["actual_cost_toman"] is not None:
            core.record_paid_ledger(row["user_id"],row["kind"],row["model"],"admin_reconciliation",
                row["final_tenths"],row["detail"],actual_provider_cost_toman=row["actual_cost_toman"])
        return {"resolved":True,"charged":True}
    usage_data=json.loads(row["usage_json"] or "{}")
    started=datetime.fromisoformat(row["started_at"]) if row["started_at"] else datetime.now(timezone.utc)-timedelta(minutes=10)
    if row["kind"]=="text":
        cost,source,note=await core.resolve_kaya_charge(row["user_id"],row["model"],usage_data,started,row["response_id"])
        actual_cost_match=re.search(r"actual_cost_toman=([0-9]+(?:\.[0-9]+)?)",str(note))
        actual_cost=float(actual_cost_match.group(1)) if actual_cost_match else None
    else:
        cost,source,note,credits,actual_cost,request_id=await core.resolve_kaya_image_charge(
            row["user_id"],row["model"],usage_data,before_total=row["before_total"],
            after_total=row["after_total"],started_at=started)
    if cost is None:
        return {"resolved":False,"charged":False,"message":"هزینه واقعی هنوز قابل تأیید نیست؛ هیچ مبلغ تخمینی ثبت نشد."}
    if row["hold_id"] is not None:
        core.wallet_refund(row["user_id"],row["reserved_tenths"],row["kind"],
            f"بازگشت رزرو پس از تطبیق مالی #{reconciliation_id}",
            refund_key=f"reconcile_refund:{reconciliation_id}",hold_id=row["hold_id"])
    with db() as c:
        c.execute("""UPDATE billing_reconciliations SET status='resolved',final_tenths=?,
            actual_cost_toman=?,detail=?,resolved_at=? WHERE id=? AND status='pending'""",
            (int(cost),actual_cost,(str(source)+"; "+str(note))[:1000],now_iso(),reconciliation_id))
    return {"resolved":True,"charged":False,"message":"هزینه واقعی تأیید شد؛ چون خروجی تحویل نشده بود هزینه‌ای از کاربر کسر نشد."}

@app.get("/v1/support")
async def support_info(user=Depends(current_user)):
    return {"telegram":"@Drnqx","message":"برای پشتیبانی، شناسه فاکتور یا متن خطا را ارسال کنید."}

class SupportIn(BaseModel):
    subject: str = Field(min_length=2,max_length=120)
    message: str = Field(min_length=5,max_length=5000)

@app.post("/v1/support/tickets")
async def create_support_ticket(body: SupportIn,user=Depends(current_user)):
    tid=uuid.uuid4().hex; stamp=now_iso()
    with db() as c:
        c.execute("INSERT INTO app_support_tickets(id,user_id,subject,message,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                  (tid,user["user_id"],body.subject,body.message,stamp,stamp))
    await notify_admin(f"درخواست پشتیبانی جدید\nکاربر: {user['user_id']}\nموضوع: {body.subject}\n{body.message[:1500]}")
    return {"ticket_id":tid,"status":"open"}

@app.get("/health")
async def health():
    try:
        with db() as c:
            c.execute("SELECT 1").fetchone()
        return {"ok":True,"api_version":"5.3.4","core_version":getattr(core,"BOT_VERSION","unknown"),
                "database":"connected"}
    except Exception:
        LOG.exception("health check failed")
        raise HTTPException(503,"دیتابیس Drn AI در دسترس نیست.")
