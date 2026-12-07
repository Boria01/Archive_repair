import asyncio
import hashlib
import io
import json
import os
import re
from pathlib import Path
from google import genai
from telegram import Bot
from telethon import TelegramClient
from telethon.sessions import StringSession

TG_API_ID = int(os.environ["TG_API_ID"].strip())
TG_API_HASH = os.environ["TG_API_HASH"].strip()
TG_SESSION = os.environ["TG_SESSION"].strip()
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
TARGET_CHANNEL_ID = int(os.environ.get("TARGET_CHANNEL_ID", "-1005684382147").strip())

MODEL_NAME = "gemini-3-flash-preview"
STATE_FILE = Path("archive_state.json")

CHANNELS = [
    "https://t.me/BIOSARCHIVE_PHOTOS",
    "https://t.me/videocard_notebook_resistance",
    "https://t.me/biosarchive",
    "https://t.me/schematicslaptop",
]

BOARD_PATTERNS = [
    r"\b6050A[A-Z0-9_-]+\b",
    r"\bLA-[A-Z0-9]+\b",
    r"\bNM-[A-Z0-9]+\b",
    r"\bMS-[A-Z0-9]+\b",
    r"\bNB[0-9]{4}[A-Z0-9_-]*\b",
    r"\b[A-Z]{2,5}[0-9]{3,5}[A-Z0-9_-]*\b",
]

tg = TelegramClient(StringSession(TG_SESSION), TG_API_ID, TG_API_HASH)
ai = genai.Client(api_key=GEMINI_API_KEY)


def load_state() -> dict:
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    else:
        data = {}
    data.setdefault("last_ids", {})
    data.setdefault("seen_hashes", [])
    data.setdefault("boards", {})
    return data


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def norm_key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", (s or "").upper()).strip("_")[:80]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fallback_board(text: str, filename: str) -> str:
    blob = f"{filename} {text}".upper()
    for pat in BOARD_PATTERNS:
        m = re.search(pat, blob)
        if m:
            return m.group(0)
    return ""


async def classify(text: str, filename: str, channel: str) -> dict:
    prompt = f"""
Разбери пост из канала ремонта ноутбуков и видеокарт.
Верни ТОЛЬКО валидный JSON без markdown:
{{
  "is_junk_or_request": false,
  "board": "",
  "model": "",
  "kind": "other",
  "note": ""
}}
Правила:
- "is_junk_or_request": true — просьбы о помощи/поиске дампа/схемы/замеров, вопросы, реклама, промо, призывы слать звёзды/ссылки без технического материала.
- "board": точная маркировка платы, чипа или платформы (например "6050A2892401-MB-A01", "MS-16GJ", "NB6590B", "SRVFG", "SRQAL").
- "model": модель ноутбука, видеокарты, процессора или устройства.
- "kind": строго одно из ["bios", "schematic", "boardview", "measurements", "other"].
- "note": краткая техническая суть до 8 слов без ссылок и промо.

Канал: {channel}
Файл: {filename}
Текст: {text[:1500]}
"""
    resp = await ai.aio.models.generate_content(model=MODEL_NAME, contents=prompt)
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resp.text or "").strip(), flags=re.S)
    return json.loads(raw)


def build_caption(board_key: str, entry: dict) -> str:
    model = entry.get("model", "")
    board = entry.get("board", "")
    files = entry.get("files", [])
    notes = entry.get("notes", [])
    kinds = sorted({f["kind"] for f in files})

    lines = []
    if model:
        lines.append(f"💻 Модель: {model}")
    lines.append(f"🧩 Плата: {board or board_key}")
    lines.append(f"📦 Файлов ({len(files)}): {', '.join(kinds)}")
    lines.append("")
    for f in files[-15:]:
        lines.append(f"• [{f['kind']}] {f['name']}")
    if notes:
        lines.append("")
        for n in notes[-4:]:
            lines.append(f"• {n}")
    return "\n".join(lines)[:1024]


async def send_stored_file(bot: Bot, file_item: dict, caption: str | None = None) -> int:
    data = bytes.fromhex(file_item["hex_blob"])
    bio = io.BytesIO(data)
    bio.name = file_item["name"]
    if file_item["is_photo"]:
        m = await bot.send_photo(chat_id=TARGET_CHANNEL_ID, photo=bio, caption=caption)
    else:
        m = await bot.send_document(chat_id=TARGET_CHANNEL_ID, document=bio, filename=file_item["name"], caption=caption)
    return m.message_id


async def republish_board(bot: Bot, state: dict, board_key: str, current_file: dict) -> None:
    entry = state["boards"][board_key]
    for mid in entry.get("tg_msg_ids", []):
        try:
            await bot.delete_message(chat_id=TARGET_CHANNEL_ID, message_id=mid)
        except Exception:
            pass

    caption = build_caption(board_key, entry)
    new_ids: list[int] = []

    # Пересылаем уже опубликованные в целевом канале сообщения, а новый файл заливаем байтами
    for existing_mid in entry.get("archive_msg_ids", []):
        try:
            copied = await bot.copy_message(
                chat_id=TARGET_CHANNEL_ID,
                from_chat_id=TARGET_CHANNEL_ID,
                message_id=existing_mid,
            )
            new_ids.append(copied.message_id)
        except Exception:
            pass

    fresh_id = await send_stored_file(bot, current_file, caption=caption if not new_ids else None)
    if new_ids:
        try:
            await bot.edit_message_caption(
                chat_id=TARGET_CHANNEL_ID,
                message_id=new_ids[0],
                caption=caption,
            )
        except Exception:
            pass
    new_ids.append(fresh_id)
    entry["archive_msg_ids"] = new_ids
    entry["tg_msg_ids"] = new_ids


async def process_channel(bot: Bot, state: dict, seen_hashes: set[str], ch_url: str) -> None:
    entity = await tg.get_entity(ch_url)
    ch_key = getattr(entity, "username", None) or ch_url
    min_id = int(state["last_ids"].get(ch_key, 0))
    max_id = min_id

    async for msg in tg.iter_messages(entity, min_id=min_id, reverse=True):
        if msg.id > max_id:
            max_id = msg.id

        if not (msg.document or msg.photo):
            continue

        text = msg.message or ""
        fname = msg.file.name if (msg.document and msg.file and msg.file.name) else f"img_{msg.id}.jpg"
        is_photo = bool(msg.photo and not msg.document)

        try:
            meta = await classify(text, fname, ch_key)
        except Exception:
            continue

        if meta.get("is_junk_or_request"):
            continue

        board_raw = (meta.get("board") or "").strip() or fallback_board(text, fname)
        model_raw = (meta.get("model") or "").strip()
        if not board_raw and not model_raw:
            continue

        raw_bytes = await msg.download_media(file=bytes)
        if not raw_bytes:
            continue

        digest = sha256_bytes(raw_bytes)
        if digest in seen_hashes:
            continue

        kind = (meta.get("kind") or "other").strip()
        note = (meta.get("note") or "").strip()
        board_key = norm_key(board_raw or model_raw)
        if not board_key:
            continue

        b_entry = state["boards"].setdefault(
            board_key,
            {
                "model": model_raw,
                "board": board_raw,
                "files": [],
                "notes": [],
                "archive_msg_ids": [],
                "tg_msg_ids": [],
            },
        )
        if model_raw and not b_entry.get("model"):
            b_entry["model"] = model_raw
        if board_raw and not b_entry.get("board"):
            b_entry["board"] = board_raw
        if note and note not in b_entry["notes"]:
            b_entry["notes"].append(note)

        safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", fname).strip(" .") or f"file_{msg.id}"
        file_meta = {
            "name": f"{msg.id}_{safe_name}",
            "kind": kind,
            "is_photo": is_photo,
            "sha256": digest,
        }
        b_entry["files"].append(file_meta)

        seen_hashes.add(digest)
        state["seen_hashes"].append(digest)
        state["last_ids"][ch_key] = max_id

        current_file_with_blob = {**file_meta, "hex_blob": raw_bytes.hex()}
        await republish_board(bot, state, board_key, current_file_with_blob)
        save_state(state)

    state["last_ids"][ch_key] = max_id
    save_state(state)


async def main() -> None:
    state = load_state()
    seen_hashes = set(state.get("seen_hashes", []))
    bot = Bot(token=BOT_TOKEN)

    async with tg, bot:
        for ch in CHANNELS:
            await process_channel(bot, state, seen_hashes, ch)


if __name__ == "__main__":
    asyncio.run(main())
