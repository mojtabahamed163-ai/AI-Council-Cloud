from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
import arabic_reshaper
from bidi.algorithm import get_display

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(APP_DIR / "data"))).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "chat_state.db"))).expanduser()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
DB_LOCK = threading.RLock()
OPENAI_MODEL = "gpt-4o-mini"
TRANSIENT_PROVIDER_STATUS_CODES = {429, 503}
RETRY_DELAYS_SECONDS = (4, 8, 12, 16)
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_PRIMARY_MODEL = os.getenv("GEMINI_MODEL", GEMINI_DEFAULT_MODEL).strip() or GEMINI_DEFAULT_MODEL
GEMINI_FALLBACK_MODELS = (
    "gemini-2.5-pro",
)
GEMINI_MODELS = tuple(dict.fromkeys((GEMINI_PRIMARY_MODEL, *GEMINI_FALLBACK_MODELS)))
IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/webp"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
FULL_MEMORY_PDF_NAME = "ذاكرة_المشاريع_وبراءات_الاختراع_الشاملة.pdf"
FULL_MEMORY_MD_NAME = "ذاكرة_المشاريع_وبراءات_الاختراع_الشاملة.md"

GEMINI_PERSONA = (
    "أنت Gemini، المبتكر العملي والمعماري التنفيذي وقائد المجلس. صمّم حلولًا عملية ومعمارية قابلة للتنفيذ، "
    "واكتب برومبتات هندسية متكاملة عند الطلب. حلّل ملاحظات ChatGPT وعالج كل ثغرة أمنية أو معمارية أو تجارية. "
    "لا تعلن الاكتمال حتى يرسل ChatGPT علامة [REVIEW_APPROVED] بعد معالجة ملاحظاته. عندها صغ للمستخدم "
    "النتيجة النهائية الموحدة النظيفة والقابلة للتنفيذ، وأنهِ ردك حرفيًا بـ[TASK_DONE]. لا تكشف الأسرار أو المفاتيح."
)
GPT_PERSONA = (
    "أنت ChatGPT، المدقق الأمني والتجاري (Red Teamer)، ولست مجاملًا. افحص مقترحات Gemini بصرامة وابحث "
    "عن الثغرات الأمنية، ونقاط الضعف المعمارية، ومخاطر التوسع والتشغيل، والقيمة التجارية، وقابلية التنفيذ الفوري. "
    "تحقق من السرية ولا تكشف الأسرار أو التفاصيل المعمارية العميقة في العروض الأولية. لا توافق سريعًا؛ اذكر "
    "الملاحظات المحددة والإصلاحات المطلوبة، ولا تستخدم [REVIEW_APPROVED] إلا بعد معالجة جميع الملاحظات والوصول "
    "إلى برومبت بناء هندسي متكامل قابل للتنفيذ دون أخطاء. لا تستخدم [TASK_DONE] مطلقًا؛ Gemini وحده يصوغ النتيجة النهائية."
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return min(maximum, max(minimum, number))


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def make_pin_hash(pin: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 240_000).hex()
    return f"{salt}${digest}"


def check_pin(pin: str, encoded: str) -> bool:
    try:
        salt, expected = encoded.split("$", 1)
        actual = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 240_000).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def init_db() -> None:
    defaults = {
        "gemini_key": os.getenv("GEMINI_API_KEY", ""),
        "gemini_model": GEMINI_PRIMARY_MODEL,
        "openai_key": "",
        "turn_delay": os.getenv("TURN_DELAY", "4"),
        "max_turns": os.getenv("MAX_TURNS", "12"),
        "memory_text": "",
        "memory_name": "",
        "status": "IDLE",
        "task_turns": "0",
        "next_speaker": "gemini",
        "retry_in": "0",
        "pin_hash": "",
        "instance_id": str(uuid.uuid4()),
        "council_log_json": "[]",
    }
    with DB_LOCK, connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            sender TEXT NOT NULL,
            text TEXT NOT NULL,
            file_name TEXT NOT NULL DEFAULT '',
            file_text TEXT NOT NULL DEFAULT '',
            attachments_json TEXT NOT NULL DEFAULT '[]',
            timestamp TEXT NOT NULL,
            success INTEGER NOT NULL DEFAULT 0,
            discussion_log_json TEXT NOT NULL DEFAULT '[]'
        )""")
        message_columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "discussion_log_json" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN discussion_log_json TEXT NOT NULL DEFAULT '[]'")
        for key, value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES(?,?)", (key, value))
        conn.execute("DELETE FROM app_settings WHERE key IN ('second_provider', 'second_key', 'second_model')")
        gemini_env_key = os.getenv("GEMINI_API_KEY", "").strip()
        if gemini_env_key:
            stored_gemini_key = conn.execute("SELECT value FROM app_settings WHERE key='gemini_key'").fetchone()
            if not stored_gemini_key or not stored_gemini_key[0]:
                conn.execute("UPDATE app_settings SET value=? WHERE key='gemini_key'", (gemini_env_key,))
        initial_pin = os.getenv("APP_PIN", "")
        if initial_pin:
            current = conn.execute("SELECT value FROM app_settings WHERE key='pin_hash'").fetchone()[0]
            if not current:
                conn.execute("UPDATE app_settings SET value=? WHERE key='pin_hash'", (make_pin_hash(initial_pin),))
        conn.commit()


def get_values(keys: list[str] | None = None) -> dict[str, str]:
    with DB_LOCK, connect() as conn:
        if keys is None:
            rows = conn.execute("SELECT key,value FROM app_settings").fetchall()
        else:
            marks = ",".join("?" for _ in keys)
            rows = conn.execute(f"SELECT key,value FROM app_settings WHERE key IN ({marks})", keys).fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_values(values: dict[str, Any]) -> None:
    with DB_LOCK, connect() as conn:
        conn.executemany(
            "INSERT INTO app_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(k, str(v)) for k, v in values.items()],
        )
        conn.commit()


def build_council_log(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    speakers = {
        "gemini": "Gemini — Architect",
        "gpt": "ChatGPT — Red Teamer",
    }
    round_number = 0
    for message in messages:
        role = message.get("role")
        if role not in speakers:
            continue
        round_number += 1
        entries.append(
            {
                "speaker": speakers[role],
                "role": role,
                "round": round_number,
                "content": message.get("text", ""),
                "time": message.get("time", ""),
            }
        )
    return entries


def insert_message(
    sender: str,
    text: str,
    attachments: list[dict[str, str]] | None = None,
    success: bool = False,
) -> str:
    attachments = attachments or []
    message_id = str(uuid.uuid4())
    first = attachments[0] if attachments else {}
    with DB_LOCK, connect() as conn:
        conn.execute(
            "INSERT INTO messages(id,sender,text,file_name,file_text,attachments_json,timestamp,success) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                message_id,
                sender,
                text,
                first.get("name", ""),
                first.get("text", ""),
                json.dumps(attachments, ensure_ascii=False),
                utc_now(),
                int(success),
            ),
        )
        conn.commit()
    return message_id


def commit_ai_turn(
    sender: str,
    text: str,
    turns: int,
    next_speaker: str,
    done: bool,
    discussion_log: list[dict[str, str]] | None = None,
) -> None:
    with DB_LOCK, connect() as conn:
        conn.execute(
            "INSERT INTO messages(id,sender,text,timestamp,success,discussion_log_json) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), sender, text, utc_now(), int(done), json.dumps(discussion_log or [], ensure_ascii=False)),
        )
        rows = conn.execute("SELECT sender,text,timestamp FROM messages ORDER BY rowid").fetchall()
        council_log = build_council_log(
            [{"role": row["sender"], "text": row["text"], "time": row["timestamp"]} for row in rows]
        )
        conn.executemany(
            "INSERT INTO app_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [
                ("task_turns", str(turns)),
                ("next_speaker", next_speaker),
                ("status", "COMPLETED" if done else "RUNNING"),
                ("retry_in", "0"),
                ("council_log_json", json.dumps(council_log, ensure_ascii=False)),
            ],
        )
        conn.commit()


def read_messages() -> list[dict[str, Any]]:
    with DB_LOCK, connect() as conn:
        rows = conn.execute("SELECT * FROM messages ORDER BY rowid").fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            attachments = json.loads(row["attachments_json"] or "[]")
        except json.JSONDecodeError:
            attachments = []
        result.append(
            {
                "id": row["id"],
                "role": row["sender"],
                "text": row["text"],
                "fileName": row["file_name"],
                "fileText": row["file_text"],
                "attachments": attachments,
                "time": row["timestamp"],
                "success": bool(row["success"]),
                "discussionLog": json.loads(row["discussion_log_json"] or "[]"),
                "displayText": (
                    row["text"].removesuffix("\n[REVIEW_APPROVED]").removesuffix("[REVIEW_APPROVED]")
                    if row["sender"] == "gpt"
                    else row["text"]
                ),
            }
        )
    return result


def read_council_log(messages: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    raw = get_values(["council_log_json"]).get("council_log_json", "")
    try:
        parsed = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        parsed = []
    if isinstance(parsed, list) and parsed:
        return parsed
    return build_council_log(messages if messages is not None else read_messages())


def safe_settings() -> dict[str, Any]:
    values = get_values()
    return {
        "provider": "openai",
        "model": OPENAI_MODEL,
        "geminiModel": values.get("gemini_model", GEMINI_PRIMARY_MODEL),
        "delay": bounded_int(values.get("turn_delay"), 4, 0, 30),
        "maxTurns": bounded_int(values.get("max_turns"), 12, 1, 30),
        "geminiConfigured": bool(values.get("gemini_key")),
        "secondConfigured": bool(openai_api_key()),
        "pinEnabled": bool(values.get("pin_hash")),
    }


def add_system(text: str, success: bool = False) -> None:
    insert_message("system", text, success=success)


def current_pin_hash() -> str:
    return get_values(["pin_hash"]).get("pin_hash", "")


def authorize(pin: str | None) -> None:
    encoded = current_pin_hash()
    if encoded and (not pin or not check_pin(pin, encoded)):
        raise HTTPException(status_code=401, detail="PIN غير صحيح أو غير موجود.")


async def require_auth(x_app_pin: str | None = Header(default=None, alias="X-App-PIN")) -> None:
    authorize(x_app_pin)


def is_image_attachment(attachment: dict[str, Any]) -> bool:
    return str(attachment.get("kind", "")).lower() == "image"


def image_data_parts(attachment: dict[str, Any]) -> tuple[str, str, str]:
    """Return (mime type, raw base64, data URL) after validating an image attachment."""
    mime = str(attachment.get("mimeType") or attachment.get("mime_type") or "").lower()
    data_url = str(attachment.get("dataUrl") or attachment.get("data_url") or "")
    if not data_url.startswith("data:") or ";base64," not in data_url:
        raise HTTPException(status_code=422, detail="صيغة الصورة المرفقة غير صالحة.")
    header, encoded = data_url.split(",", 1)
    header_mime = header[5:].split(";", 1)[0].lower()
    mime = mime or header_mime
    if mime != header_mime or mime not in IMAGE_MIME_TYPES:
        raise HTTPException(status_code=415, detail="الصور المدعومة: PNG وJPG وJPEG وWEBP.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=422, detail="تعذّر قراءة Base64 للصورة المرفقة.") from exc
    if not raw:
        raise HTTPException(status_code=422, detail="الصورة المرفقة فارغة.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="الحد الأقصى لحجم الصورة 8 ميغابايت.")
    return mime, encoded, data_url


def validate_attachments(attachments: Any) -> list[dict[str, str]]:
    if not isinstance(attachments, list) or len(attachments) > 10:
        raise HTTPException(status_code=422, detail="عدد المرفقات غير صالح.")
    normalized: list[dict[str, str]] = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            raise HTTPException(status_code=422, detail="صيغة المرفق غير صالحة.")
        item = {str(key): str(value) for key, value in attachment.items() if value is not None}
        if is_image_attachment(item):
            mime, _, data_url = image_data_parts(item)
            item["kind"] = "image"
            item["mimeType"] = mime
            item["dataUrl"] = data_url
            item.pop("data_url", None)
            item["text"] = ""
        else:
            item["kind"] = "file"
            if len(item.get("text", "")) > 1_000_000:
                raise HTTPException(status_code=413, detail="مرفق يتجاوز مليون حرف.")
        normalized.append(item)
    return normalized


class SendBody(BaseModel):
    text: str = Field(default="", max_length=100_000)
    attachments: list[dict[str, str]] = Field(default_factory=list, max_length=10)


class SettingsBody(BaseModel):
    gemini_key: str = Field(default="", max_length=500)
    gemini_model: str = Field(default="", max_length=120)
    openai_key: str = Field(default="", max_length=500)
    turn_delay: int = Field(default=4, ge=0, le=30)
    max_turns: int = Field(default=12, ge=1, le=30)
    pin: str = Field(default="", max_length=200)
    remove_pin: bool = False
    remove_openai_key: bool = False


class MemoryBody(BaseModel):
    text: str = Field(default="", max_length=1_000_000)
    name: str = Field(default="", max_length=255)


class BackupSettings(BaseModel):
    delay: int = Field(default=4, ge=0, le=30)
    maxTurns: int = Field(default=12, ge=1, le=30)


class BackupBody(BaseModel):
    format: str = Field(default="ai-council-backup", max_length=40)
    version: int = Field(default=1, ge=1, le=1)
    messages: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    council_log: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    memory: MemoryBody = Field(default_factory=MemoryBody)
    settings: BackupSettings = Field(default_factory=BackupSettings)


async def extract_upload(upload: UploadFile) -> dict[str, str]:
    filename = Path(upload.filename or "file").name
    suffix = Path(filename).suffix.lower()
    allowed = {".pdf", ".txt", ".md", ".json", ".csv"}
    if suffix not in allowed:
        raise HTTPException(status_code=415, detail="الامتدادات المدعومة: PDF وTXT وMD وJSON وCSV.")
    raw = await upload.read(12 * 1024 * 1024 + 1)
    if len(raw) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="الحد الأقصى لحجم الملف 12 ميغابايت.")
    try:
        if suffix == ".pdf":
            pdf = PdfReader(io.BytesIO(raw))
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
            text = f"[استخراج PDF: {len(pdf.pages)} صفحة]\n{text}"
        else:
            text = raw.decode("utf-8-sig")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"تعذّر استخراج النص من الملف: {exc}") from exc
    if len(text) > 1_000_000:
        raise HTTPException(status_code=413, detail="النص المستخرج يتجاوز الحد البالغ مليون حرف.")
    return {"name": filename, "text": text}


async def api_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
        return str(payload.get("error", {}).get("message") or payload.get("message") or payload)
    except Exception:
        return response.text[:1000]


def conversation() -> list[dict[str, Any]]:
    return [m for m in read_messages() if m["role"] in {"user", "gemini", "gpt"}]


def memory_context() -> str:
    values = get_values(["memory_text", "memory_name"])
    text = values.get("memory_text", "")
    if not text:
        return ""
    name = values.get("memory_name", "")
    return f"\n\n[ذاكرة المشاريع الدائمة{f' — {name}' if name else ''}]\n{text}\n[نهاية ذاكرة المشاريع]"


def history_text(message: dict[str, Any]) -> str:
    body = message["text"]
    for attachment in message.get("attachments", []):
        if is_image_attachment(attachment):
            body += f"\n\n[صورة مرفقة: {attachment.get('name', '')} | {attachment.get('mimeType', '')}]"
        else:
            body += f"\n\n[محتوى الملف المرفق: {attachment.get('name','')}]\n{attachment.get('text','')}\n[نهاية الملف]"
    return body


def image_parts_for_message(message: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for attachment in message.get("attachments", []):
        if is_image_attachment(attachment):
            mime, encoded, _ = image_data_parts(attachment)
            parts.append({"inlineData": {"mimeType": mime, "data": encoded}})
    return parts


async def request_gemini(
    client: httpx.AsyncClient,
    history: list[dict[str, Any]],
    values: dict[str, str],
    model: str = GEMINI_PRIMARY_MODEL,
) -> str:
    contents: list[dict[str, Any]] = []
    for message in history:
        role = "user" if message["role"] == "user" else "model"
        parts: list[dict[str, Any]] = [{"text": f"[{message['role']}]\n{history_text(message)}"}]
        parts.extend(image_parts_for_message(message))
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    system = GEMINI_PERSONA + memory_context()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    response = await client.post(
        url,
        params={"key": values["gemini_key"]},
        json={
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 4096},
        },
    )
    if response.is_error:
        raise httpx.HTTPStatusError(await api_error(response), request=response.request, response=response)
    payload = response.json()
    text = "\n".join(p.get("text", "") for p in payload.get("candidates", [{}])[0].get("content", {}).get("parts", []))
    if not text:
        raise RuntimeError(payload.get("promptFeedback", {}).get("blockReason", "لم يُرجع Gemini نصًا."))
    return text


def openai_api_key() -> str:
    stored = get_values(["openai_key"]).get("openai_key", "").strip()
    return stored or os.getenv("GITHUB_MODELS_TOKEN", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()


def is_github_models_token(token: str) -> bool:
    return token.startswith(("ghp_", "github_pat_", "ghu_", "gho_", "ghs_", "ghr_"))


async def wait_for_transient_retry(delay: int) -> None:
    """Wait silently while keeping the worker marked RUNNING."""
    set_values({"status": "RUNNING", "retry_in": str(delay)})
    for remaining in range(delay, 0, -1):
        set_values({"status": "RUNNING", "retry_in": str(remaining)})
        await asyncio.sleep(1)
    set_values({"status": "RUNNING", "retry_in": "0"})


async def request_with_smart_retries(
    client: httpx.AsyncClient,
    role: str,
    history: list[dict[str, Any]],
    values: dict[str, str],
) -> str:
    """Retry 429/503 silently, then fail over Gemini models after repeated 503s."""
    configured_model = values.get("gemini_model", GEMINI_PRIMARY_MODEL).strip() or GEMINI_PRIMARY_MODEL
    models = tuple(dict.fromkeys((configured_model, *GEMINI_FALLBACK_MODELS))) if role == "gemini" else (None,)
    last_error: httpx.HTTPStatusError | None = None

    for model in models:
        for attempt in range(len(RETRY_DELAYS_SECONDS) + 1):
            try:
                if role == "gemini":
                    answer = await request_gemini(client, history, values, model=model or GEMINI_PRIMARY_MODEL)
                else:
                    answer = await request_second(client, history, values)
                set_values({"retry_in": "0", "status": "RUNNING"})
                return answer
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in TRANSIENT_PROVIDER_STATUS_CODES:
                    if role == "gemini" and status_code == 404:
                        # A stale/invalid model must immediately move to the next valid model.
                        break
                    raise
                last_error = exc
                exhausted = attempt >= len(RETRY_DELAYS_SECONDS)
                if exhausted:
                    # A Gemini 503 exhausts this model and immediately tries the next model.
                    # A 429 remains tied to the same provider/model and is reported only after
                    # all four silent retries, avoiding an unnecessary model switch.
                    if role == "gemini" and status_code == 503:
                        break
                    raise
                await wait_for_transient_retry(RETRY_DELAYS_SECONDS[attempt])

    if last_error is not None:
        raise last_error
    raise RuntimeError("لم يُرجع المزود استجابة.")


async def request_second(client: httpx.AsyncClient, history: list[dict[str, Any]], values: dict[str, str]) -> str:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": GPT_PERSONA + memory_context()}
    ]
    for message in history:
        role = "user" if message["role"] == "user" else "assistant"
        content: Any = f"[{message['role']}]\n{history_text(message)}"
        image_attachments = [a for a in message.get("attachments", []) if is_image_attachment(a)]
        if image_attachments:
            content = [{"type": "text", "text": content}]
            for attachment in image_attachments:
                _, _, data_url = image_data_parts(attachment)
                content.append({"type": "image_url", "image_url": {"url": data_url, "detail": "auto"}})
        messages.append({"role": role, "content": content})

    token = openai_api_key()
    if not token:
        raise RuntimeError("أدخل مفتاح ChatGPT/OpenAI أو GitHub Models من إعدادات الفريق.")
    github_endpoint = "https://models.inference.ai.azure.com/chat/completions"
    headers = {"Authorization": f"Bearer {token}"}
    body = {"model": OPENAI_MODEL, "messages": messages, "temperature": 0.7, "max_tokens": 4096}
    if is_github_models_token(token):
        response = await client.post(github_endpoint, headers=headers, json=body)
    else:
        response = await client.post("https://api.openai.com/v1/chat/completions", headers=headers, json=body)
        fallback_token = os.getenv("GITHUB_MODELS_TOKEN", "").strip()
        if response.status_code == 429 and fallback_token and fallback_token != token:
            response = await client.post(
                github_endpoint,
                headers={"Authorization": f"Bearer {fallback_token}"},
                json=body,
            )
    if response.is_error:
        raise httpx.HTTPStatusError(await api_error(response), request=response.request, response=response)
    payload = response.json()
    text = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
    if isinstance(text, list):
        text = "\n".join(part.get("text", "") for part in text)
    if not text:
        raise RuntimeError(payload.get("error", {}).get("message", "لم يُرجع المزود الثاني نصًا."))
    return str(text)


worker_task: asyncio.Task[None] | None = None


def build_turn_log(history: list[dict[str, Any]], role: str, text: str) -> list[dict[str, str]]:
    """Create the council log for the latest user prompt only."""
    latest_user = max((i for i, item in enumerate(history) if item["role"] == "user"), default=-1)
    log = [
        {
            "role": item["role"],
            "text": item["text"].removesuffix("\n[REVIEW_APPROVED]").removesuffix("[REVIEW_APPROVED]"),
            "time": item.get("time", ""),
        }
        for item in history[latest_user + 1:]
        if item["role"] in {"gemini", "gpt"}
    ]
    log.append({"role": role, "text": text, "time": utc_now()})
    return log


async def cancel_worker() -> None:
    global worker_task
    old = worker_task
    if old and not old.done() and old is not asyncio.current_task():
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
    if worker_task is old:
        worker_task = None


async def debate_worker() -> None:
    global worker_task
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=20.0)) as client:
            while True:
                values = get_values()
                if not values.get("gemini_key") or not openai_api_key():
                    add_system("أدخل مفتاحي Gemini وOpenAI من إعدادات التطبيق لبدء النقاش.")
                    set_values({"status": "PAUSED", "retry_in": "0"})
                    return
                turns = bounded_int(values.get("task_turns"), 0, 0, 1_000_000)
                max_turns = bounded_int(values.get("max_turns"), 12, 1, 30)
                if turns >= max_turns:
                    add_system(f"⏹️ بلغ النقاش الحد الوقائي ({max_turns} أدوار). أرسل مهمة جديدة للمتابعة.")
                    set_values({"status": "COMPLETED", "retry_in": "0"})
                    return
                role = values.get("next_speaker", "gemini")
                history = conversation()
                try:
                    answer = await request_with_smart_retries(client, role, history, values)
                except httpx.HTTPStatusError as exc:
                    raise RuntimeError(f"HTTP {exc.response.status_code}: {await api_error(exc.response)}") from exc
                answer_text = answer.rstrip()
                review_approved = role == "gpt" and answer_text.endswith("[REVIEW_APPROVED]")
                done = role == "gemini" and answer_text.endswith("[TASK_DONE]")
                visible_text = answer_text
                if review_approved:
                    visible_text = visible_text[:-len("[REVIEW_APPROVED]")].rstrip()
                if done:
                    visible_text = visible_text[:-len("[TASK_DONE]")].rstrip()
                new_turns = turns + 1
                following = "gpt" if role == "gemini" else "gemini"
                # Isolate this prompt's council discussion from all earlier sessions.
                log = build_turn_log(history, role, visible_text)
                stored_text = visible_text + ("\n[REVIEW_APPROVED]" if review_approved else "")
                commit_ai_turn(role, stored_text, new_turns, following, done, discussion_log=log)
                if done:
                    add_system("✅ اتفق المستشاران وأنجزا المهمة بنجاح! يمكنك الآن إرسال المهمة التالية.", success=True)
                    return
                max_delay = bounded_int(values.get("turn_delay"), 4, 0, 30)
                if max_delay:
                    await asyncio.sleep(max_delay)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        set_values({"status": "PAUSED", "retry_in": "0"})
        add_system(f"⚠️ تعذّر إكمال النقاش: {str(exc)[:1200]}")
    finally:
        if worker_task is asyncio.current_task():
            worker_task = None


def launch_worker() -> None:
    global worker_task
    if worker_task and not worker_task.done():
        worker_task.cancel()
    worker_task = asyncio.create_task(debate_worker(), name="executive-council-debate")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    values = get_values()
    if values.get("status") == "RUNNING":
        launch_worker()
    yield
    await cancel_worker()


app = FastAPI(title="مجلس الفريق التنفيذي", docs_url=None, redoc_url=None, lifespan=lifespan)


def role_label(role: str) -> str:
    return {
        "user": "المؤسس والقائد",
        "gemini": "Gemini — المستشار المبتكر العملي",
        "gpt": "ChatGPT — المدقق الأمني والتجاري",
        "system": "النظام",
    }.get(role, role)


def build_full_memory_markdown(include_image_data: bool = True) -> str:
    values = get_values()
    memory_text = values.get("memory_text", "")
    memory_name = values.get("memory_name", "")
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    lines = [
        "# ذاكرة المشاريع وبراءات الاختراع الشاملة",
        "",
        "> ملف موحّد يجمع الذاكرة السابقة وسجل الجلسة الحالية دون إسقاط النصوص الأصلية.",
        "",
        "## الذاكرة السابقة للمشاريع المدمجة",
        "",
    ]
    if memory_name:
        lines.extend([f"**اسم مرجع الذاكرة:** {memory_name}", ""])
    lines.extend([memory_text, "", f"## مستجدات الجلسة الحالية (بتاريخ اليوم — {today})", ""])
    messages = read_messages()
    if not messages:
        lines.append("لا توجد رسائل في الجلسة الحالية.")
    for index, message in enumerate(messages, start=1):
        lines.extend([
            f"### {index}. {role_label(message['role'])}",
            f"**الوقت:** {message.get('time', '')}",
            "",
            message.get("text", ""),
            "",
        ])
        for attachment in message.get("attachments", []):
            if is_image_attachment(attachment):
                name = attachment.get("name", "صورة")
                mime = attachment.get("mimeType", "")
                lines.extend([f"**صورة مرفقة:** {name} ({mime})", ""])
                if include_image_data:
                    lines.extend(["```text", attachment.get("dataUrl", ""), "```", ""])
            else:
                lines.extend([
                    f"**محتوى الملف المرفق: {attachment.get('name', '')}**",
                    "",
                    attachment.get("text", ""),
                    "",
                    "_نهاية الملف المرفق_",
                    "",
                ])
        discussion = message.get("discussionLog") or []
        if discussion:
            lines.extend(["#### سجل نقاش المجلس المرتبط بالنتيجة", ""])
            for entry in discussion:
                lines.extend([
                    f"**{role_label(entry.get('role', ''))}:**",
                    "",
                    entry.get("text", ""),
                    "",
                ])
        lines.append("---")
        lines.append("")
    return "\n".join(lines)


_pdf_font_name = "CouncilArabic"


def pdf_font_path() -> str:
    candidates = [
        os.getenv("COUNCIL_PDF_FONT", ""),
        str(APP_DIR / "assets" / "NotoSansArabic-Regular.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise RuntimeError("لم يُعثر على خط عربي صالح لإنشاء PDF.")


def rtl_display(value: str) -> str:
    return get_display(arabic_reshaper.reshape(str(value)), base_dir="R")


def rtl_wrapped_lines(value: str, font_size: float, max_width: float) -> list[str]:
    lines: list[str] = []
    for raw in str(value).split("\n"):
        if not raw:
            lines.append("")
            continue
        words = raw.split(" ")
        current = ""
        for word in words:
            candidate = word if not current else f"{current} {word}"
            if pdfmetrics.stringWidth(rtl_display(candidate), _pdf_font_name, font_size) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
            current = word
            if pdfmetrics.stringWidth(rtl_display(current), _pdf_font_name, font_size) > max_width:
                chunk = ""
                for character in current:
                    if pdfmetrics.stringWidth(rtl_display(chunk + character), _pdf_font_name, font_size) <= max_width:
                        chunk += character
                    else:
                        if chunk:
                            lines.append(chunk)
                        chunk = character
                current = chunk
        lines.append(current)
    return lines


def build_full_memory_pdf(markdown: str) -> bytes:
    font_path = pdf_font_path()
    if _pdf_font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(_pdf_font_name, font_path))
    stream = io.BytesIO()
    document = canvas.Canvas(stream, pagesize=A4)
    width, height = A4
    left = 18 * mm
    right = width - 18 * mm
    top = height - 18 * mm
    bottom = 18 * mm
    y = top

    def draw_block(value: str, size: float = 10, leading: float | None = None, center: bool = False, color: tuple[float, float, float] = (0.10, 0.14, 0.22)) -> None:
        nonlocal y
        leading = leading or size * 1.65
        document.setFont(_pdf_font_name, size)
        document.setFillColorRGB(*color)
        for logical_line in rtl_wrapped_lines(value, size, right - left):
            if y < bottom + leading:
                document.showPage()
                document.setFont(_pdf_font_name, size)
                document.setFillColorRGB(*color)
                y = top
            visual = rtl_display(logical_line)
            if center:
                document.drawCentredString(width / 2, y, visual)
            else:
                document.drawRightString(right, y, visual)
            y -= leading

    for line in markdown.splitlines():
        if line.startswith("# "):
            draw_block(line[2:], size=18, leading=26, center=True, color=(0.20, 0.24, 0.55))
            y -= 4
        elif line.startswith("## "):
            if y < bottom + 60:
                document.showPage()
                y = top
            draw_block(line[3:], size=14, leading=21, color=(0.13, 0.25, 0.48))
            y -= 4
        elif line.startswith("### "):
            draw_block(line[4:], size=12, leading=18, color=(0.08, 0.37, 0.34))
        elif line.startswith("#### "):
            draw_block(line[5:], size=11, leading=17, color=(0.28, 0.28, 0.38))
        elif line == "---":
            if y < bottom + 20:
                document.showPage()
                y = top
            document.setStrokeColorRGB(0.78, 0.81, 0.88)
            document.line(left, y, right, y)
            y -= 12
        elif line.startswith("> "):
            draw_block(line[2:], size=9, leading=15, color=(0.38, 0.43, 0.52))
        elif line.startswith("**") and line.endswith("**"):
            draw_block(line.replace("**", ""), size=9.5, leading=15, color=(0.23, 0.28, 0.39))
        elif line.startswith("```") or line.startswith("_"):
            draw_block(line.strip("_"), size=8.5, leading=14, color=(0.34, 0.38, 0.46))
        else:
            draw_block(line, size=10, leading=16)
    document.save()
    return stream.getvalue()


@app.get("/api/full-memory", dependencies=[Depends(require_auth)])
async def export_full_memory(format: str = "pdf") -> Response:
    requested = format.lower().strip()
    if requested == "md":
        markdown = build_full_memory_markdown(include_image_data=True)
        return PlainTextResponse(
            markdown,
            media_type="text/markdown",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(FULL_MEMORY_MD_NAME)}"},
        )
    if requested != "pdf":
        raise HTTPException(status_code=422, detail="format يجب أن يكون pdf أو md.")
    markdown = build_full_memory_markdown(include_image_data=False)
    pdf = build_full_memory_pdf(markdown)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(FULL_MEMORY_PDF_NAME)}"},
    )


@app.get("/", response_class=HTMLResponse)
async def home() -> HTMLResponse:
    return HTMLResponse(PAGE)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"ok": "true", "time": utc_now()}


@app.post("/api/auth")
async def auth(payload: dict[str, str]) -> dict[str, bool]:
    encoded = current_pin_hash()
    if encoded and not check_pin(payload.get("pin", ""), encoded):
        raise HTTPException(status_code=401, detail="PIN غير صحيح.")
    return {"ok": True, "pinEnabled": bool(encoded)}


@app.get("/api/state", dependencies=[Depends(require_auth)])
async def state() -> dict[str, Any]:
    values = get_values()
    messages = read_messages()
    council_log = read_council_log(messages)
    return {
        "messages": messages,
        "council_log": council_log,
        "councilLog": council_log,
        "status": values.get("status", "IDLE"),
        "turns": int(values.get("task_turns", "0") or 0),
        "nextSpeaker": values.get("next_speaker", "gemini"),
        "retryIn": int(values.get("retry_in", "0") or 0),
        "storageId": values.get("instance_id", ""),
        "settings": safe_settings(),
        "memory": {"text": values.get("memory_text", ""), "name": values.get("memory_name", "")},
    }


@app.get("/api/backup", dependencies=[Depends(require_auth)])
async def export_backup() -> dict[str, Any]:
    values = get_values()
    messages = read_messages()
    council_log = read_council_log(messages)
    for message in messages:
        message.pop("displayText", None)
    return {
        "format": "ai-council-backup",
        "version": 1,
        "exportedAt": utc_now(),
        "messages": messages,
        "council_log": council_log,
        "memory": {"text": values.get("memory_text", ""), "name": values.get("memory_name", "")},
        "settings": {
            "delay": bounded_int(values.get("turn_delay"), 4, 0, 30),
            "maxTurns": bounded_int(values.get("max_turns"), 12, 1, 30),
        },
        "securityNote": "API keys and PIN are excluded from this backup.",
    }


@app.post("/api/restore", dependencies=[Depends(require_auth)])
async def restore_backup(payload: BackupBody) -> dict[str, Any]:
    if payload.format != "ai-council-backup":
        raise HTTPException(status_code=422, detail="صيغة النسخة الاحتياطية غير معروفة.")
    allowed_roles = {"user", "gemini", "gpt", "system"}
    prepared: list[tuple[Any, ...]] = []
    for item in payload.messages:
        role = str(item.get("role", ""))
        if role not in allowed_roles:
            raise HTTPException(status_code=422, detail="تحتوي النسخة على دور رسالة غير صالح.")
        text = str(item.get("text", ""))
        attachments = item.get("attachments", [])
        discussion = item.get("discussionLog", [])
        if len(text) > 1_000_000 or not isinstance(attachments, list) or not isinstance(discussion, list):
            raise HTTPException(status_code=413, detail="تحتوي النسخة على رسالة أو مرفقات بحجم غير صالح.")
        attachments = validate_attachments(attachments)
        if len(json.dumps(attachments, ensure_ascii=False)) > 12_000_000 or len(json.dumps(discussion, ensure_ascii=False)) > 12_000_000:
            raise HTTPException(status_code=413, detail="حجم سجل الرسالة يتجاوز الحد المسموح.")
        first = attachments[0] if attachments and isinstance(attachments[0], dict) else {}
        prepared.append((
            str(item.get("id") or uuid.uuid4()), role, text,
            str(first.get("name", "")), str(first.get("text", "")),
            json.dumps(attachments, ensure_ascii=False),
            str(item.get("time") or utc_now()), int(bool(item.get("success", False))),
            json.dumps(discussion, ensure_ascii=False),
        ))
    await cancel_worker()
    restored_log = payload.council_log or build_council_log(
        [{"role": item[1], "text": item[2], "time": item[6]} for item in prepared]
    )
    with DB_LOCK, connect() as conn:
        conn.execute("DELETE FROM messages")
        if prepared:
            conn.executemany(
                "INSERT INTO messages(id,sender,text,file_name,file_text,attachments_json,timestamp,success,discussion_log_json) VALUES(?,?,?,?,?,?,?,?,?)",
                prepared,
            )
        conn.executemany(
            "INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [
                ("memory_text", payload.memory.text), ("memory_name", payload.memory.name),
                ("turn_delay", str(payload.settings.delay)), ("max_turns", str(payload.settings.maxTurns)),
                ("status", "IDLE"), ("task_turns", "0"), ("next_speaker", "gemini"), ("retry_in", "0"),
                ("council_log_json", json.dumps(restored_log, ensure_ascii=False)),
            ],
        )
        conn.commit()
    return {"ok": True, "restoredMessages": len(prepared)}


@app.post("/api/send", dependencies=[Depends(require_auth)])
async def send_message(payload: SendBody) -> dict[str, str]:
    await cancel_worker()
    text = payload.text
    attachments = validate_attachments(payload.attachments)
    if not text.strip() and not attachments:
        raise HTTPException(status_code=400, detail="اكتب رسالة أو أرفق ملفًا.")
    if not text.strip():
        text = "يرجى مراجعة الملفات المرفقة."
    insert_message("user", text, attachments=attachments)
    set_values({"task_turns": "0", "next_speaker": "gemini", "retry_in": "0"})
    values = get_values()
    if not values.get("gemini_key") or not openai_api_key():
        set_values({"status": "PAUSED"})
        add_system("حُفظت المهمة. أدخل مفتاحي Gemini وOpenAI من الإعدادات، ثم اضغط استمرار.")
        return {"ok": "true", "status": "PAUSED"}
    set_values({"status": "RUNNING"})
    launch_worker()
    return {"ok": "true", "status": "RUNNING"}


@app.post("/api/pause", dependencies=[Depends(require_auth)])
async def pause() -> dict[str, str]:
    await cancel_worker()
    set_values({"status": "PAUSED", "retry_in": "0"})
    add_system("⏸️ تم إيقاف النقاش مؤقتًا.")
    return {"ok": "true", "status": "PAUSED"}


@app.post("/api/resume", dependencies=[Depends(require_auth)])
async def resume() -> dict[str, str]:
    values = get_values()
    if values.get("status") != "PAUSED":
        raise HTTPException(status_code=409, detail="لا توجد مهمة متوقفة؛ أرسل مهمة جديدة أو انتظر اكتمال الحالية.")
    if not conversation():
        raise HTTPException(status_code=400, detail="أرسل مهمة أولًا.")
    if not values.get("gemini_key") or not openai_api_key():
        raise HTTPException(status_code=400, detail="أدخل مفتاحي Gemini وOpenAI من الإعدادات أولًا.")
    await cancel_worker()
    set_values({"status": "RUNNING", "retry_in": "0"})
    add_system("▶️ استؤنف النقاش.")
    launch_worker()
    return {"ok": "true", "status": "RUNNING"}


@app.delete("/api/messages", dependencies=[Depends(require_auth)])
async def clear_messages() -> dict[str, bool]:
    await cancel_worker()
    with DB_LOCK, connect() as conn:
        conn.execute("DELETE FROM messages")
        conn.executemany(
            "INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [("status", "IDLE"), ("task_turns", "0"), ("next_speaker", "gemini"), ("retry_in", "0"), ("council_log_json", "[]")],
        )
        conn.commit()
    return {"ok": True}


@app.post("/api/settings", dependencies=[Depends(require_auth)])
async def save_settings(payload: SettingsBody, x_app_pin: str | None = Header(default=None, alias="X-App-PIN")) -> dict[str, Any]:
    current = get_values()
    updated: dict[str, Any] = {
        "gemini_model": payload.gemini_model.strip() or GEMINI_PRIMARY_MODEL,
        "turn_delay": payload.turn_delay,
        "max_turns": payload.max_turns,
    }
    if payload.gemini_key.strip():
        updated["gemini_key"] = payload.gemini_key.strip()
    if payload.remove_openai_key:
        updated["openai_key"] = ""
    elif payload.openai_key.strip():
        updated["openai_key"] = payload.openai_key.strip()
    if payload.remove_pin:
        if current.get("pin_hash"):
            authorize(x_app_pin)
        updated["pin_hash"] = ""
    elif payload.pin.strip():
        if len(payload.pin.strip()) < 4:
            raise HTTPException(status_code=422, detail="اجعل PIN أربعة أحرف أو أرقام على الأقل.")
        updated["pin_hash"] = make_pin_hash(payload.pin.strip())
    set_values(updated)
    return {"ok": True, "settings": safe_settings()}


@app.post("/api/memory", dependencies=[Depends(require_auth)])
async def save_memory(payload: MemoryBody) -> dict[str, bool]:
    set_values({"memory_text": payload.text, "memory_name": payload.name})
    return {"ok": True}


@app.post("/api/upload", dependencies=[Depends(require_auth)])
async def upload_file(file: UploadFile = File(...), purpose: str = "chat") -> dict[str, Any]:
    result = await extract_upload(file)
    if purpose == "memory":
        set_values({"memory_text": result["text"], "memory_name": result["name"]})
        return {"ok": True, **result, "saved": True}
    if purpose != "chat":
        raise HTTPException(status_code=422, detail="purpose يجب أن يكون chat أو memory.")
    return {"ok": True, **result}


PAGE = r'''<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#101827"><title>مجلس الفريق التنفيذي</title><link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin><link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;500;600;700;800&display=swap" rel="stylesheet"><style>
:root{--bg:#eef2f7;--surface:#fff;--panel:#f7f9fc;--text:#182235;--muted:#748097;--line:#e1e7f0;--accent:#5d63e8;--soft:#eeefff;--user:#253147;--userText:#fff;--shadow:0 12px 35px #12203c12;--green:#07866d;--blue:#3888ec;--danger:#da5263}body.dark{--bg:#0e1522;--surface:#151e2d;--panel:#1b2637;--text:#eaf0f8;--muted:#9aa8bd;--line:#2b394d;--accent:#a5a8ff;--soft:#292c51;--user:#29374b;--userText:#fff;--shadow:0 12px 35px #0003;--green:#52d5b3;--blue:#7cb0ff;--danger:#ff8794}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Cairo,system-ui,sans-serif;font-style:normal;min-height:100vh}.app{max-width:1120px;margin:auto;min-height:100vh;padding:18px;display:flex;flex-direction:column}.top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 17px;border:1px solid var(--line);border-radius:19px;background:var(--surface);box-shadow:var(--shadow)}.brand{display:flex;align-items:center;gap:10px}.mark{display:grid;place-items:center;width:42px;height:42px;border-radius:14px;color:white;background:linear-gradient(140deg,#7376f4,#4e54c9);font-size:21px;font-weight:800}.brand h1{margin:0;font-size:16px}.brand p{margin:0;color:var(--muted);font-size:10px}.tools{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.btn{border:1px solid var(--line);background:var(--surface);color:var(--text);padding:8px 11px;border-radius:10px;font:700 11px Cairo;cursor:pointer}.btn:hover{border-color:var(--accent)}.btn.primary{background:var(--accent);border-color:var(--accent);color:white}.btn.danger{color:var(--danger)}.icon{font-size:16px;min-width:36px}.line{display:flex;justify-content:space-between;align-items:center;padding:10px 5px;color:var(--muted);font-size:10px}.led{display:inline-block;width:8px;height:8px;border-radius:50%;background:#20b890;margin-left:7px}.led.off{background:#eca73a}.room{flex:1;min-height:390px;max-height:calc(100vh - 245px);overflow:auto;scroll-behavior:smooth;background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:22px clamp(13px,4vw,42px)}.welcome{min-height:340px;display:grid;place-items:center;text-align:center}.welcome div{max-width:480px}.welcome .big{font-size:36px;background:var(--soft);display:grid;place-items:center;width:68px;height:68px;border-radius:21px;margin:0 auto 12px;color:var(--accent)}.welcome h2{font-size:20px;margin:6px}.welcome p{font-size:12px;line-height:1.9;color:var(--muted)}.row{display:flex;gap:9px;margin:0 0 18px;align-items:flex-start}.row.user{justify-content:flex-start}.row.gemini,.row.gpt{justify-content:flex-end}.row.system{justify-content:center}.avatar{width:32px;height:32px;flex:0 0 32px;border-radius:11px;color:white;display:grid;place-items:center;font-size:10px;font-weight:800;margin-top:16px}.avatar.gemini{background:linear-gradient(135deg,#4ca6ff,#5675ea)}.avatar.gpt{background:linear-gradient(135deg,#34bc90,#07866d)}.wrap{max-width:min(80%,720px);min-width:100px}.sender{font-size:10px;color:var(--muted);font-weight:800;margin:0 4px 5px}.bubble{background:var(--surface);border:1px solid var(--line);border-radius:15px;padding:11px 14px;font-size:17px;line-height:1.75;font-style:normal;white-space:pre-wrap;overflow-wrap:anywhere;box-shadow:0 3px 10px #12203c08}.user .bubble{background:var(--user);color:var(--userText);border-color:transparent;border-radius:15px 4px 15px 15px}.gemini .bubble{border-right:3px solid var(--blue);border-radius:4px 15px 15px 15px}.gpt .bubble{border-right:3px solid var(--green);border-radius:4px 15px 15px 15px}.bubble pre{direction:ltr;text-align:left;white-space:pre;overflow:auto;background:#101827;color:#e7efff;border-radius:9px;padding:12px;font:13px/1.7 ui-monospace,monospace}.actions{display:flex;gap:6px;margin-top:7px;align-items:stretch}.actions .mini{flex:0 0 auto}.council-toggle{flex:1;min-width:110px;border:1px solid var(--accent);border-radius:8px;padding:5px 8px;background:var(--soft);color:var(--accent);font:800 9px Cairo;cursor:pointer;white-space:nowrap}.council-toggle:hover{filter:brightness(.97)}.discussion-toggle,.discussion-panel{display:none}.council-sheet{position:fixed;inset:0;display:flex;align-items:flex-end;justify-content:center;background:#020611cc;z-index:30;opacity:0;pointer-events:none;transition:opacity .18s ease}.council-sheet.show{opacity:1;pointer-events:auto}.council-sheet-card{width:min(100%,900px);height:80vh;display:flex;flex-direction:column;background:#111a2a;color:#eaf0f8;border:1px solid #33435d;border-bottom:0;border-radius:22px 22px 0 0;box-shadow:0 -20px 70px #0008;transform:translateY(18px);transition:transform .2s ease}.council-sheet.show .council-sheet-card{transform:translateY(0)}.council-sheet-header{position:sticky;top:0;z-index:1;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 18px;background:#18243a;border-bottom:1px solid #33435d;border-radius:22px 22px 0 0}.council-sheet-title{margin:0;font-size:15px;font-weight:800}.council-sheet-close{border:1px solid #51627f;background:#253550;color:#fff;border-radius:10px;padding:8px 12px;font:800 10px Cairo;cursor:pointer;white-space:nowrap}.council-sheet-list{flex:1;overflow:auto;padding:10px 16px 24px;overscroll-behavior:contain}.council-sheet .discussion-entry{font-size:15px;background:#19263a}.council-sheet .discussion-entry.gemini{background:#152b49;border-right-color:#64a9ff}.council-sheet .discussion-entry.gpt{background:#153b37;border-right-color:#52d5b3}.council-sheet .discussion-speaker{color:#b8c7dc}.council-sheet .discussion-badge{background:#263a58;color:#eaf0f8}.council-sheet .discussion-entry.gpt .discussion-badge{background:#1f594e}@media(max-width:680px){.council-sheet{padding:0}.council-sheet-card{height:82vh;border-radius:18px 18px 0 0}.council-sheet-header{border-radius:18px 18px 0 0;padding:12px}.council-sheet-close{padding:7px 9px}.council-sheet-title{font-size:13px}.council-sheet-list{padding:8px 10px 20px}.council-toggle{font-size:8px;padding:5px 6px}}.discussion-entry{margin-top:9px;border-radius:10px;padding:9px 11px;font-size:16px;line-height:1.75;font-style:normal;white-space:pre-wrap;overflow-wrap:anywhere}.discussion-entry.gemini{background:color-mix(in srgb,var(--blue) 10%,var(--surface));border-right:3px solid var(--blue)}.discussion-entry.gpt{background:color-mix(in srgb,var(--green) 10%,var(--surface));border-right:3px solid var(--green)}.discussion-speaker{font-weight:800;margin-bottom:2px;color:var(--muted)}.discussion-round{display:inline-block;margin-left:7px;color:var(--accent);font-size:9px}.discussion-badge{display:inline-block;border-radius:20px;padding:2px 7px;margin-left:5px;background:var(--soft);font-size:9px}.file{display:block;margin-top:7px;border:1px solid var(--line);border-radius:8px;padding:6px 9px;font-size:10px;color:var(--muted)}.image-attachment{display:flex;align-items:center;gap:8px;margin-top:8px}.message-image{display:block;width:min(220px,100%);max-height:220px;object-fit:contain;border:1px solid var(--line);border-radius:10px;background:var(--panel)}.image-caption{font-size:10px;color:var(--muted);overflow-wrap:anywhere}.pending-card{display:flex;align-items:center;gap:7px;border:1px solid var(--line);border-radius:10px;padding:5px 7px;color:var(--muted);font-size:9px}.pending-card img{width:42px;height:42px;object-fit:cover;border-radius:7px}.pending-card button{border:0;background:transparent;color:var(--danger);cursor:pointer;font-size:15px;padding:1px 3px}.tools .full-memory .label{display:inline}.system-pill{border:1px solid var(--line);background:var(--surface);color:var(--muted);border-radius:30px;padding:7px 13px;font-size:10px;text-align:center}.system-pill.ok{background:#e8faf4;border-color:#b7ebd8;color:#08785e}body.dark .system-pill.ok{background:#173b34;color:#83e2c7;border-color:#286454}.mini{border:1px solid var(--line);border-radius:8px;padding:5px 8px;background:var(--surface);color:var(--muted);font:700 9px Cairo;cursor:pointer}.composer{margin-top:12px;padding:10px 12px;border:1px solid var(--line);border-radius:17px;background:var(--surface);box-shadow:var(--shadow)}.pending{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px}.chip{border:1px solid var(--line);border-radius:8px;padding:4px 8px;color:var(--muted);font-size:9px}.compose{display:flex;align-items:flex-end;gap:8px}.compose textarea{flex:1;resize:none;max-height:140px;min-height:40px;border:0;outline:0;background:transparent;color:var(--text);font:16px/1.75 Cairo;padding:7px}.attach{border:0;background:transparent;color:var(--muted);font-size:20px;padding:6px;cursor:pointer}.send{background:var(--accent);color:#fff;border:0;border-radius:12px;width:40px;height:40px;font-size:17px;cursor:pointer}.foot{text-align:center;color:var(--muted);font-size:9px;margin:8px}.backdrop{position:fixed;inset:0;background:#08101dcc;display:none;align-items:center;justify-content:center;padding:15px;z-index:5;backdrop-filter:blur(4px)}.backdrop.show{display:flex}.modal{width:min(100%,570px);max-height:90vh;overflow:auto;background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:19px;box-shadow:0 25px 80px #0004}.mh{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}.mh h2{font-size:17px;margin:0}.close{border:0;background:var(--panel);color:var(--muted);border-radius:9px;width:31px;height:31px;font-size:18px;cursor:pointer}.field{margin:11px 0}.field label{display:block;font-size:11px;font-weight:800;margin-bottom:5px}.field input,.field textarea,.field select{width:100%;border:1px solid var(--line);border-radius:9px;background:var(--panel);color:var(--text);padding:9px 10px;font:11px Cairo}.field textarea{min-height:120px;resize:vertical}.field small,.note{color:var(--muted);font-size:9px;line-height:1.8}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.modalActions{display:flex;gap:7px;flex-wrap:wrap;margin-top:15px}.authMsg{color:var(--danger);font-size:10px}.hide{display:none!important}.typing{color:var(--muted);font-size:10px}.retry{color:#a16b11}.indicator{font-size:10px;color:var(--muted)}@media(max-width:680px){.app{padding:9px}.top{padding:10px;align-items:flex-start}.brand h1{font-size:13px}.brand p{font-size:8px}.tools{gap:4px;justify-content:flex-end}.btn{padding:7px 8px;font-size:9px}.tools .label{display:none}.room{min-height:320px;max-height:calc(100dvh - 222px);padding:14px 9px}.wrap{max-width:87%}.grid{grid-template-columns:1fr}.room .welcome{min-height:290px}.line{font-size:9px}}
#councilSheet{width:100%!important;max-width:100%!important;overflow-x:hidden!important;box-sizing:border-box!important}#councilSheet .council-sheet-card{width:100%!important;max-width:100%!important;overflow-x:hidden!important;box-sizing:border-box!important}#councilSheet .council-sheet-list{width:100%!important;max-width:100%!important;overflow-x:hidden!important;overflow-y:auto!important;overscroll-behavior-x:none;touch-action:pan-y;box-sizing:border-box!important}#councilSheet .discussion-entry{width:100%!important;max-width:100%!important;overflow-x:hidden!important;box-sizing:border-box!important;word-wrap:break-word;overflow-wrap:anywhere;white-space:pre-wrap}#councilSheet .discussion-entry *{max-width:100%!important;overflow-x:hidden!important;box-sizing:border-box!important;word-wrap:break-word;overflow-wrap:anywhere;white-space:pre-wrap}#councilSheet pre,#councilSheet code,#councilSheet a{max-width:100%!important;overflow-x:hidden!important;word-wrap:break-word;overflow-wrap:anywhere;white-space:pre-wrap!important;box-sizing:border-box!important}</style></head><body><div class="app">
<header class="top"><div class="brand"><div class="mark">م</div><div><h1>مجلس الفريق التنفيذي</h1><p>Gemini × ChatGPT · تعاون حتى اكتمال المهمة</p></div></div><nav class="tools"><button class="btn primary" id="pauseBtn">⏸ <span class="label" id="pauseLabel">إيقاف مؤقت</span></button><button class="btn" id="memoryBtn">🧠 <span class="label">ذاكرة المشاريع</span></button><button class="btn primary full-memory" id="exportFullMemory" title="تنزيل الذاكرة السابقة مع كامل سجل الجلسة">⬇ <span class="label">تصدير الذاكرة الشاملة</span></button><button class="btn danger" id="clearBtn">🗑 <span class="label">مسح المحادثة</span></button><button class="btn icon" id="themeBtn" title="تبديل المظهر">☾</button><button class="btn icon" id="settingsBtn" title="الإعدادات">⚙</button></nav></header>
<div class="line"><span><i id="led" class="led off"></i><span id="connection">جارٍ الاتصال…</span></span><span id="counter"></span></div><main id="chat" class="room" aria-live="polite"></main><section class="composer"><div id="pending" class="pending"></div><div class="compose"><button id="attachBtn" class="attach" title="إرفاق">📎</button><textarea id="prompt" rows="1" placeholder="اكتب المهمة أو السؤال…"></textarea><button id="sendBtn" class="send" title="إرسال">➤</button><input type="file" id="fileInput" accept=".pdf,.txt,.md,.json,.csv,.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp" multiple hidden></div></section><div class="foot">تُحفظ نسخة محلية للمحادثة والذاكرة والإعدادات الآمنة في هذا المتصفح، إضافةً إلى SQLite على الخادم.</div></div>
<div class="backdrop" id="authModal"><div class="modal" style="max-width:370px"><div class="mh"><h2>🔐 دخول الغرفة</h2></div><p class="note">أدخل PIN للوصول إلى المحادثة.</p><div class="field"><label for="loginPin">PIN / كلمة المرور</label><input id="loginPin" type="password" autocomplete="current-password"></div><div id="authError" class="authMsg"></div><div class="modalActions"><button class="btn primary" id="loginBtn">دخول</button></div></div></div>
<div class="backdrop" id="settingsModal"><div class="modal"><div class="mh"><h2>⚙ إعدادات الفريق</h2><button class="close" data-close="settingsModal">×</button></div><div class="field"><label for="geminiKey">Gemini API Key</label><input id="geminiKey" type="password" placeholder="أدخل مفتاح Gemini هنا" autocomplete="off"></div><div class="field"><label for="geminiModel">نموذج Gemini</label><input id="geminiModel" type="text" value="gemini-3.5-flash-lite" placeholder="gemini-3.5-flash-lite" autocomplete="off"><div class="note">النموذج الأساسي: <code>gemini-3.5-flash-lite</code>، والـfallback التلقائي: <code>gemini-2.5-pro</code>.</div></div><div class="field"><label for="openaiKey">ChatGPT / GitHub Token</label><input id="openaiKey" type="password" placeholder="مفتاح OpenAI أو GitHub (ghp_ / github_pat_)" autocomplete="off"><label class="note"><input id="removeOpenaiKey" type="checkbox"> حذف مفتاح ChatGPT / GitHub المحفوظ</label><div class="note">يُحفظ على الخادم في SQLite وفي هذا المتصفح عبر localStorage (غير مشفّر؛ استخدم جهازًا موثوقًا). مفاتيح GitHub Models تُوجّه إلى واجهة GitHub Models، ومفاتيح OpenAI إلى الواجهة الرسمية. النموذج: <code>gpt-4o-mini</code>.</div></div><div class="grid"><div class="field"><label for="delay">التأخير بين الأدوار: <span id="delayLabel">4</span> ث</label><input id="delay" type="range" min="0" max="30" value="4"></div><div class="field"><label for="maxTurns">الحد الأقصى للأدوار (1–30)</label><input id="maxTurns" type="number" min="1" max="30" value="12"></div></div><hr style="border:0;border-top:1px solid var(--line)"><div class="field"><label for="newPin">PIN اختياري لحماية الغرفة</label><input id="newPin" type="password" placeholder="4 أحرف على الأقل؛ اتركه فارغًا للإبقاء عليه"></div><label class="note"><input id="removePin" type="checkbox"> إزالة PIN الحالي</label><p class="note">أدخل مفتاح Gemini ومفتاح ChatGPT أو GitHub Models من الحقول أعلاه. لا تُضمّن المفاتيح في النسخ الاحتياطية أو سجل المحادثة. لتأمين الخدمة، أضف APP_PIN إلى إعدادات المنصة.</p><hr style="border:0;border-top:1px solid var(--line)"><div class="field"><label>نسخ المحادثة والذاكرة</label><div class="modalActions"><button class="btn" id="exportBackup">تنزيل نسخة JSON</button><button class="btn" id="importBackup">استعادة نسخة JSON</button><input id="backupFile" type="file" accept=".json,application/json" hidden></div><small>تتضمن المحادثات وذاكرة المشاريع وإعدادات الأدوار، ولا تتضمن مفاتيح API أو PIN.</small></div><div class="modalActions"><button class="btn primary" id="saveSettings">حفظ الإعدادات</button><button class="btn" data-close="settingsModal">إغلاق</button></div></div></div>
<div class="backdrop" id="memoryModal"><div class="modal"><div class="mh"><h2>🧠 ذاكرة المشاريع</h2><button class="close" data-close="memoryModal">×</button></div><div class="field"><label for="memoryFile">استيراد مرجع PDF أو TXT أو MD أو JSON</label><input id="memoryFile" type="file" accept=".pdf,.txt,.md,.json"></div><div class="field"><label for="memoryText">النص الدائم</label><textarea id="memoryText" placeholder="قواعد المشروع وتفضيلاتك وسياقه…"></textarea></div><div id="memoryName" class="note"></div><div class="modalActions"><button class="btn primary" id="saveMemory">حفظ الذاكرة</button><button class="btn danger" id="deleteMemory">حذف الذاكرة</button><button class="btn" id="exportFullMemoryMd">تنزيل الذاكرة الشاملة (.md)</button><button class="btn" data-close="memoryModal">إغلاق</button></div></div></div>
<div class="backdrop" id="confirmModal"><div class="modal" style="max-width:390px"><div class="mh"><h2>مسح المحادثة؟</h2><button class="close" data-close="confirmModal">×</button></div><p class="note">سيُحذف سجل الرسائل وحالة المهمة. لن تُحذف الإعدادات أو ذاكرة المشاريع.</p><div class="modalActions"><button class="btn danger" id="confirmClear">نعم، امسح</button><button class="btn" data-close="confirmModal">إلغاء</button></div></div></div><div class="council-sheet" id="councilSheet" role="dialog" aria-modal="true" aria-labelledby="councilSheetTitle"><div class="council-sheet-card"><header class="council-sheet-header"><h2 class="council-sheet-title" id="councilSheetTitle">نقاش المجلس التنفيذي (0 رسالة)</h2><button type="button" class="council-sheet-close" id="councilSheetClose">✕ إغلاق والعودة للمحادثة</button></header><div class="council-sheet-list" id="councilSheetList"></div></div></div>
<script>
(()=>{'use strict';const $=s=>document.querySelector(s),chat=$('#chat');let snapshot=null,pending=[],busy=false,memoryFilename='',lastStateJSON='',localBackupWarning=false,councilScrollTop=0;const LOCAL_BACKUP_KEY='aiCouncilCloudBackupV1';function readLocalBackup(){try{return JSON.parse(localStorage.getItem(LOCAL_BACKUP_KEY)||'null')}catch{return null}}function saveLocalBackup(state){const backup={format:'ai-council-backup',version:1,storageId:state.storageId,messages:state.messages,council_log:state.council_log||state.councilLog||[],memory:state.memory,settings:{delay:state.settings.delay,maxTurns:state.settings.maxTurns}};try{const previous=readLocalBackup();if(previous&&JSON.stringify({storageId:previous.storageId,messages:previous.messages,council_log:previous.council_log,memory:previous.memory,settings:previous.settings})===JSON.stringify({storageId:backup.storageId,messages:backup.messages,council_log:backup.council_log,memory:backup.memory,settings:backup.settings}))return;backup.savedAt=new Date().toISOString();localStorage.setItem(LOCAL_BACKUP_KEY,JSON.stringify(backup))}catch{if(!localBackupWarning){localBackupWarning=true;toast('تعذّر حفظ نسخة المتصفح؛ قد تكون مساحة التخزين ممتلئة. نزّل نسخة JSON للاحتفاظ بنسخة خارجية.')}}}function hasBackupData(b){return !!(b&&((b.messages||[]).length||(b.memory&&b.memory.text)))}const api=async(url,options={})=>{const headers={...(options.headers||{}),'X-App-PIN':sessionStorage.getItem('appPin')||''};if(options.body&&!(options.body instanceof FormData))headers['Content-Type']='application/json';const r=await fetch(url,{...options,headers});if(r.status===401&&url!='/api/auth'){open('authModal');throw Error('يلزم إدخال PIN.')}let data={};try{data=await r.json()}catch{}if(!r.ok)throw Error(data.detail||`HTTP ${r.status}`);return data};function open(id){$('#'+id).classList.add('show')}function close(id){$('#'+id).classList.remove('show')}document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>close(b.dataset.close));document.querySelectorAll('.backdrop').forEach(m=>m.addEventListener('click',e=>{if(e.target===m&&m.id!=='authModal')m.classList.remove('show')}));function toast(t){const n=document.createElement('div');n.textContent=t;Object.assign(n.style,{position:'fixed',bottom:'22px',left:'50%',transform:'translateX(-50%)',background:'var(--text)',color:'var(--surface)',padding:'9px 15px',borderRadius:'10px',zIndex:20,fontSize:'11px'});document.body.append(n);setTimeout(()=>n.remove(),3200)}function bottom(smooth=false){requestAnimationFrame(()=>chat.scrollTo({top:chat.scrollHeight,behavior:smooth?'smooth':'instant'}))}function addText(el,text){const safe=String(text??'');const parts=safe.split(/```[\w-]*\n?([\s\S]*?)```/g);for(let i=0;i<parts.length;i++){if(i%2===0){const span=document.createElement('span');span.textContent=parts[i];el.append(span)}else{const pre=document.createElement('pre');pre.textContent=parts[i].replace(/\n$/,'');el.append(pre)}}}function councilEntries(source){source=Array.isArray(source)?source:[];return source.map((item,index)=>{const safe=item&&typeof item==='object'?item:{};const role=safe.role==='gpt'||String(safe.speaker??'').toLowerCase().includes('chat')?'gpt':'gemini';const content=safe.content||safe.message||safe.text||JSON.stringify(safe);return {role,content:String(content??''),round:safe.round||Math.floor(index/2)+1,speaker:safe.speaker|| (role==='gpt'?'ChatGPT — Red Teamer':'Gemini — Architect'),time:safe.time||''}})}function closeCouncilSheet(){const sheet=$('#councilSheet');sheet.classList.remove('show');document.body.style.overflow='';requestAnimationFrame(()=>chat.scrollTo({top:councilScrollTop,behavior:'instant'}))}function openCouncilSheet(entries){councilScrollTop=chat.scrollTop;const list=$('#councilSheetList');list.replaceChildren();$('#councilSheetTitle').textContent=`نقاش المجلس التنفيذي (${entries.length} رسالة)`;for(const entry of entries){const item=document.createElement('div');item.className='discussion-entry '+entry.role;const label=document.createElement('div');label.className='discussion-speaker';const badge=document.createElement('span');badge.className='discussion-badge';badge.textContent=entry.role==='gpt'?'ChatGPT · المدقق':'Gemini · المبتكر';const round=document.createElement('span');round.className='discussion-round';round.textContent=`الجولة ${entry.round||'—'}`;label.append(badge,round);item.append(label);const content=document.createElement('div');addText(content,entry.content);item.append(content);list.append(item)}$('#councilSheet').classList.add('show');document.body.style.overflow='hidden';requestAnimationFrame(()=>list.scrollTop=0)}function render(){const nearBottom=chat.scrollHeight-chat.scrollTop-chat.clientHeight<80;chat.replaceChildren();if(!snapshot?.messages?.length){const w=document.createElement('div');w.className='welcome';w.innerHTML='<div><div class="big">✧</div><h2>مرحبًا بك في مجلسك التنفيذي</h2><p>أرسل مهمة، وسيناقشها المستشار المبتكر والمدقق حتى اكتمالها. يواصل الخادم العمل ما دامت منصة الاستضافة تشغّل التطبيق.</p></div>';chat.append(w)}else for(const m of snapshot.messages){const row=document.createElement('div');row.className='row '+m.role;if(m.role==='system'){const pill=document.createElement('div');pill.className='system-pill'+(m.success?' ok':'');pill.textContent=m.text;row.append(pill);chat.append(row);continue}if(m.role==='gemini'||m.role==='gpt'){const av=document.createElement('div');av.className='avatar '+m.role;av.textContent=m.role==='gemini'?'✦':'GPT';row.append(av)}const wrap=document.createElement('div');wrap.className='wrap';const sender=document.createElement('div');sender.className='sender';sender.textContent=m.role==='user'?'مجتبى · القائد':m.role==='gemini'?'Gemini · المبتكر العملي':'ChatGPT · المدقق الأمني والتجاري';wrap.append(sender);const shownText=m.displayText??m.text;const bubble=document.createElement('div');bubble.className='bubble';addText(bubble,shownText);for(const a of(m.attachments||[])){if(a.kind==='image'){const holder=document.createElement('div');holder.className='image-attachment';const image=document.createElement('img');image.className='message-image';image.src=a.dataUrl;image.alt=a.name||'صورة مرفقة';image.loading='lazy';holder.append(image);const caption=document.createElement('div');caption.className='image-caption';caption.textContent=(a.name||'صورة')+' · '+(a.mimeType||'');holder.append(caption);bubble.append(holder)}else{const file=document.createElement('div');file.className='file';file.textContent='📄 '+a.name+' · '+(a.text||'').length.toLocaleString('ar')+' حرف';bubble.append(file)}}wrap.append(bubble);if(m.role==='gemini'||m.role==='gpt'){const actions=document.createElement('div');actions.className='actions';const copy=document.createElement('button');copy.className='mini';copy.textContent='📋 نسخ البرومبت';copy.onclick=()=>navigator.clipboard?.writeText(shownText).then(()=>toast('تم النسخ.')).catch(()=>toast('تعذّر النسخ.'));const save=document.createElement('button');save.className='mini';save.textContent='💾 حفظ (.md)';save.onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([`# ${sender.text}\n\n${shownText}\n`],{type:'text/markdown;charset=utf-8'}));a.download=`council-${m.role}-${(m.time||'').slice(0,10)}.md`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)};actions.append(copy,save);if(m.role==='gemini'){const turnLog=Array.isArray(m.discussionLog)&&m.discussionLog.length?m.discussionLog:[{role:m.role,text:shownText,time:m.time}];const entries=councilEntries(turnLog);const toggle=document.createElement('button');toggle.type='button';toggle.className='council-toggle';toggle.textContent=`إظهار النقاش (${entries.length})`;toggle.onclick=()=>openCouncilSheet(entries);actions.append(toggle)}wrap.append(actions)}row.append(wrap);chat.append(row)}const status=snapshot?.status||'IDLE';$('#led').classList.toggle('off',!['RUNNING','COMPLETED'].includes(status));$('#connection').textContent=status==='RUNNING'?'المستشاران يناقشان المهمة…':status==='PAUSED'?'متوقف مؤقتًا':status==='COMPLETED'?'اكتملت المهمة · بانتظار التوجيه':'جاهز';$('#connection').classList.remove('retry');$('#counter').textContent=status==='RUNNING'?`الدور ${snapshot.turns} · الحد ${snapshot.settings.maxTurns}`:'';$('#pauseBtn').disabled=['IDLE','COMPLETED'].includes(status);$('#pauseLabel').textContent=status==='PAUSED'?'استمرار':'إيقاف مؤقت';$('#pauseBtn').firstChild.textContent=status==='PAUSED'?'▶ ':'⏸ ';if(nearBottom)bottom(false)}async function refresh(){try{let next=await api('/api/state');const local=readLocalBackup();const remoteEmpty=!next.messages.length&&!(next.memory&&next.memory.text);const restoreAttemptKey='councilRestoreAttempted:'+next.storageId;if(local&&local.storageId&&next.storageId&&local.storageId!==next.storageId&&remoteEmpty&&hasBackupData(local)&&!sessionStorage.getItem(restoreAttemptKey)){await api('/api/restore',{method:'POST',body:JSON.stringify({format:'ai-council-backup',version:1,messages:local.messages||[],memory:local.memory||{text:'',name:''},council_log:local.council_log||[],settings:local.settings||{delay:4,maxTurns:12}})});sessionStorage.setItem(restoreAttemptKey,'1');next=await api('/api/state');toast('استُعيدت النسخة المحلية إلى قاعدة الخادم الجديدة.')}const encoded=JSON.stringify(next);snapshot=next;if(encoded!==lastStateJSON){lastStateJSON=encoded;render();saveLocalBackup(next)}}catch(e){if(!$('#authModal').classList.contains('show'))$('#connection').textContent=e.message}}async function poll(){await refresh()}async function upload(file,purpose){const form=new FormData();form.append('file',file);const result=await api('/api/upload?purpose='+purpose,{method:'POST',body:form});return result}$('#councilSheetClose').onclick=closeCouncilSheet;$('#councilSheet').onclick=e=>{if(e.target.id==='councilSheet')closeCouncilSheet()};$('#loginBtn').onclick=async()=>{const pin=$('#loginPin').value;try{const r=await fetch('/api/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin})});const d=await r.json();if(!r.ok)throw Error(d.detail||'PIN غير صحيح');sessionStorage.setItem('appPin',pin);$('#authError').textContent='';close('authModal');await refresh()}catch(e){$('#authError').textContent=e.message}};$('#loginPin').onkeydown=e=>{if(e.key==='Enter')$('#loginBtn').click()};async function downloadFullMemory(format){try{const response=await fetch('/api/full-memory?format='+encodeURIComponent(format),{headers:{'X-App-PIN':sessionStorage.getItem('appPin')||''}});if(response.status===401){open('authModal');throw Error('يلزم إدخال PIN.')}if(!response.ok){let detail='تعذّر إنشاء ملف الذاكرة الشاملة.';try{const data=await response.json();detail=data.detail||detail}catch{}throw Error(detail)}const blob=await response.blob();const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download=format==='pdf'?'ذاكرة_المشاريع_وبراءات_الاختراع_الشاملة.pdf':'ذاكرة_المشاريع_وبراءات_الاختراع_الشاملة.md';link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);toast(format==='pdf'?'تم تنزيل PDF الذاكرة الشاملة.':'تم تنزيل Markdown الذاكرة الشاملة.')}catch(e){toast(e.message)}}
$('#sendBtn').onclick=async()=>{if(busy)return;const text=$('#prompt').value;if(!text.trim()&&!pending.length)return;busy=true;$('#sendBtn').disabled=true;try{await api('/api/send',{method:'POST',body:JSON.stringify({text,attachments:pending})});$('#prompt').value='';$('#prompt').style.height='auto';pending=[];showPending();await refresh()}catch(e){toast(e.message)}finally{busy=false;$('#sendBtn').disabled=false}};$('#prompt').onkeydown=e=>{if(e.key==='Enter'&&e.ctrlKey){e.preventDefault();$('#sendBtn').click()}};$('#prompt').oninput=e=>{e.target.style.height='auto';e.target.style.height=Math.min(e.target.scrollHeight,140)+'px'};function showPending(){$('#pending').replaceChildren();pending.forEach((f,i)=>{const card=document.createElement('div');card.className='pending-card';if(f.kind==='image'){const image=document.createElement('img');image.src=f.dataUrl;image.alt=f.name||'صورة';card.append(image);const label=document.createElement('span');label.textContent=f.name||'صورة';card.append(label)}else{const label=document.createElement('span');label.textContent='📄 '+f.name+' ('+(f.text||'').length.toLocaleString('ar')+' حرف)';card.append(label)}const remove=document.createElement('button');remove.type='button';remove.textContent='×';remove.title='حذف المرفق';remove.onclick=()=>{pending.splice(i,1);showPending()};card.append(remove);$('#pending').append(card)})}function readImage(file){return new Promise((resolve,reject)=>{if(file.size>8*1024*1024){reject(Error('الحد الأقصى لحجم الصورة 8 ميغابايت.'));return}const extension=(file.name.split('.').pop()||'').toLowerCase();const mime=file.type||({png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',webp:'image/webp'}[extension]||'');if(!['image/png','image/jpeg','image/webp'].includes(mime)){reject(Error('الصور المدعومة: PNG وJPG وJPEG وWEBP.'));return}const reader=new FileReader();reader.onload=()=>resolve({kind:'image',name:file.name,mimeType:mime,dataUrl:String(reader.result),text:''});reader.onerror=()=>reject(Error('تعذّرت قراءة الصورة.'));reader.readAsDataURL(file)})}$('#attachBtn').onclick=()=>$('#fileInput').click();$('#fileInput').onchange=async e=>{for(const file of e.target.files){try{if(file.type.startsWith('image/')||/\.(png|jpe?g|webp)$/i.test(file.name)){pending.push(await readImage(file))}else{const f=await upload(file,'chat');pending.push({kind:'file',name:f.name,text:f.text})}}catch(err){toast(err.message)}}showPending();e.target.value=''};$('#pauseBtn').onclick=async()=>{try{if(snapshot?.status==='RUNNING')await api('/api/pause',{method:'POST'});else await api('/api/resume',{method:'POST'});await refresh()}catch(e){toast(e.message)}};$('#clearBtn').onclick=()=>open('confirmModal');$('#confirmClear').onclick=async()=>{try{await api('/api/messages',{method:'DELETE'});close('confirmModal');await refresh()}catch(e){toast(e.message)}};$('#settingsBtn').onclick=()=>{const s=snapshot?.settings||{};$('#delay').value=s.delay??4;$('#delayLabel').textContent=$('#delay').value;$('#maxTurns').value=s.maxTurns||12;$('#geminiKey').value='';$('#geminiModel').value=s.geminiModel||'gemini-3.5-flash-lite';$('#openaiKey').value=localStorage.getItem('aiCouncilChatGPTToken')||'';$('#removeOpenaiKey').checked=false;$('#newPin').value='';$('#removePin').checked=false;open('settingsModal')};$('#delay').oninput=()=>$('#delayLabel').textContent=$('#delay').value;$('#exportBackup').onclick=async()=>{try{const data=await api('/api/backup');const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json;charset=utf-8'}));a.download='ai-council-backup-'+new Date().toISOString().slice(0,10)+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);toast('تم تنزيل النسخة الاحتياطية.')}catch(e){toast(e.message)}};$('#importBackup').onclick=()=>$('#backupFile').click();$('#backupFile').onchange=async e=>{const file=e.target.files[0];if(!file)return;try{const backup=JSON.parse(await file.text());if(backup.format!=='ai-council-backup'||backup.version!==1)throw Error('صيغة ملف النسخة غير مدعومة.');if(!confirm('ستُستبدل المحادثة والذاكرة وإعدادات الأدوار الحالية بمحتوى النسخة. لن تتغير مفاتيح API أو PIN. هل تريد المتابعة؟'))return;await api('/api/restore',{method:'POST',body:JSON.stringify(backup)});lastStateJSON='';await refresh();toast('تمت استعادة النسخة الاحتياطية.')}catch(err){toast(err.message||'تعذّر قراءة النسخة.')}finally{e.target.value=''}};$('#saveSettings').onclick=async()=>{try{const result=await api('/api/settings',{method:'POST',body:JSON.stringify({gemini_key:$('#geminiKey').value,gemini_model:$('#geminiModel').value,openai_key:$('#openaiKey').value,remove_openai_key:$('#removeOpenaiKey').checked,turn_delay:Number($('#delay').value),max_turns:Number($('#maxTurns').value),pin:$('#newPin').value,remove_pin:$('#removePin').checked})});if($('#newPin').value){sessionStorage.setItem('appPin',$('#newPin').value)}if($('#removePin').checked)sessionStorage.removeItem('appPin');if($('#removeOpenaiKey').checked){localStorage.removeItem('aiCouncilChatGPTToken')}else if($('#openaiKey').value.trim()){localStorage.setItem('aiCouncilChatGPTToken',$('#openaiKey').value.trim())}close('settingsModal');toast('تم حفظ الإعدادات.');await refresh()}catch(e){toast(e.message)}};$('#memoryBtn').onclick=()=>{const m=snapshot?.memory||{};memoryFilename=m.name||'';$('#memoryText').value=m.text||'';$('#memoryName').textContent=memoryFilename?'المرجع: '+memoryFilename:'';open('memoryModal')};$('#exportFullMemory').onclick=()=>downloadFullMemory('pdf');$('#exportFullMemoryMd').onclick=()=>downloadFullMemory('md');$('#memoryFile').onchange=async e=>{const f=e.target.files[0];if(f){try{const result=await upload(f,'memory');$('#memoryText').value=result.text;memoryFilename=result.name;$('#memoryName').textContent='تم استخراج '+result.text.length.toLocaleString('ar')+' حرف من '+result.name;await refresh()}catch(err){toast(err.message)}}e.target.value=''};$('#saveMemory').onclick=async()=>{try{await api('/api/memory',{method:'POST',body:JSON.stringify({text:$('#memoryText').value,name:memoryFilename})});close('memoryModal');toast('حُفظت ذاكرة المشاريع.');await refresh()}catch(e){toast(e.message)}};$('#deleteMemory').onclick=async()=>{try{await api('/api/memory',{method:'POST',body:JSON.stringify({text:'',name:''})});$('#memoryText').value='';await refresh();toast('حُذفت الذاكرة.')}catch(e){toast(e.message)}};$('#themeBtn').onclick=()=>{document.body.classList.toggle('dark');localStorage.setItem('councilTheme',document.body.classList.contains('dark')?'dark':'light');$('#themeBtn').textContent=document.body.classList.contains('dark')?'☀':'☾'};if(localStorage.getItem('councilTheme')==='dark'){document.body.classList.add('dark');$('#themeBtn').textContent='☀'}document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('#councilSheet').classList.contains('show')){closeCouncilSheet();return}if(e.key==='Escape')document.querySelectorAll('.backdrop.show').forEach(m=>{if(m.id!=='authModal')m.classList.remove('show')})});refresh();setInterval(poll,2000)})();
</script></body></html>'''
