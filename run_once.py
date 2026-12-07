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
MAX_STORED_HASHES = 20000

CHANNELS = [
    "https://t.me/BIOSARCHIVE_PHOTOS",
    "https://t.me/videocard_notebook_resistance",
    "https://t.me/biosarchive",
    "https://t.me/schematicslaptop",
]

BOARD_PATTERNS = [
    r"\b6050A[A-Z0-9_-]{4,}\b",
    r"\bLA-[A-Z0-9]{3,10}\b",
    r"\bNM-[A-Z0-9]{3,10}\b",
    r"\bMS-[A-Z0-9]{3,10}\b",
    r"\bNB[0-9]{4}[A-Z0-9_-]*\b",
    r"\bDA0[A-Z0-9]{4,10}\b",
    r"\bEP[A-Z0-9]{4,10}\b",
    r"\b[A-Z]{2,5}[0-9]{3,5}[A-Z0-9_-]*\b",
]

REV_PATTERNS = [
    r"(?i)\b(?:rev(?:ision)?|ver(?:sion)?|v)\s*[-_.:]?\s*([0-9]+(?:\.[0-9]+)?|[a-z][0-9]{1,2})\b",
    r"(?i)\b(?:mb|pcb|board)[-_ ]*(rev[-_.]?[0-9a-z]+|[a-z][0-9]{1,2})\b",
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
    if len(state.get("seen_hashes", [])) > MAX_STORED_HASHES:
        state["seen_hashes"] = state["seen_hashes"][-MAX_STORED_HASHES:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_board(text: str, filename: str) -> str:
    blob = f"{filename} {text}".upper()
    for pat in BOARD_PATTERNS:
        m = re.search(pat, blob)
        if m:
            return m.group(0).strip("_-")
    return ""


def extract_rev(text: str, filename: str) -> str:
    blob = f"{filename} {text}"
    for pat in REV_PATTERNS:
        m = re.search(pat, blob)
        if m:
            val = re.sub(r"^(?:rev(?:ision)?|ver(?:sion)?|v)[-_:.\s]*", "", m.group(1) if m.lastindex else m.group(0), flags=re.I)
            val = re.sub(r"[^A-Za-z0-9.]+", "", val).upper()
            if val:
                return val if val.startswith(("REV", "V")) else f"REV {val}"
    return ""


def base_board_key(board_raw: str, model_raw: str) -> str:
    src = (board_raw or model_raw or "").upper()
    # Срезаем типичные суффиксы ревизий в конце строки маркировки, чтобы ревизии шли в одну карточку
    src = re.sub(r"[-_ ]*(?:REV[-_.]?[A-Z0-9.]+|VER[-_.]?[A-Z0-9.]+|MB[-_.]?[A-Z0-9.]+)$", "", src)
    key = re.sub(r"[^A-Z0-9]+", "_", src).strip("_")
    return key[:80]


def fallback_kind(filename: str, text: str) -> str:
    ext = Path(filename).suffix.lower()
    blob = f"{filename} {text}".lower()
    if ext in {".bin", ".rom", ".cap", ".fd", ".ec", ".wph"} or "bios" in blob or "ec " in blob or "дамп" in blob:
        return "bios"
    if ext in {".brd", ".bv", ".fz", ".asc", ".cad", ".tvw"} or "boardview" in blob or "bv" in blob:
        return "boardview"
    if ext == ".pdf" or "schematic" in blob or "схема" in blob:
        return "schematic"
    if any(k in blob for k in ("замер", "сопротивл", "ом", "ohm", "gnd", "диал", "падение", "дроссел", "pl", "pq", "pu")):
        return "measurements"
    return "other"


async def classify(text: str, filename: str, channel: str) -> dict:
    prompt = f"""
Разбери пост из канала ремонта ноутбуков и видеокарт.
Верни ТОЛЬКО валидный JSON без markdown:
{{
  "is_junk_or_request": false,
  "board": "",
  "rev": "",
  "model": "",
  "kind": "other",
  "note": ""
}}
Правила:
- "is_junk_or_request": true — просьбы помочь/найти дамп/схему/замеры, вопросы, реклама, промо, призывы слать звёзды/ссылки без технического материала.
- "board": базовая маркировка платы/чипа/платформы без хвоста ревизии (например "6050A2892401", "LA-1234P", "MS-16GJ", "NB6590B").
- "rev": ревизия платы или прошивки, если указана (например "REV 1.0", "A01", "V1.2"), иначе "".
- "model": модель ноутбука, видеокарты или устройства.
- "kind": строго одно из:
  * "bios" — дампы BIOS/EC/SPI/ME (.bin, .rom, .cap, .fd, прошивки);
  * "schematic" — принципиальные схемы (.pdf, схемы питания/цепей);
  * "boardview" — boardview / расположение элементов (.brd, .bv, .fz, .asc, .cad);
  * "measurements" — карты/таблицы/фото замеров сопротивлений относительно GND, напряжений, падений в диодном режиме;
  * "other" — прочее по теме.
- "note": краткая техническая суть до 8 слов (например "замеры сопротивлений по дросселям" или "схема питания CPU"), без ссылок и промо.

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

    tags = []
    for f in files:
        rev = f.get("rev", "")
        tags.append(f"{f['kind']} ({rev})" if rev else f["kind"])
    uniq_tags = list(dict.fromkeys(tags))

    header_lines = []
    if model:
        header_lines.append(f"💻 Модель: {model}")
    header_lines.append(f"🧩 Плата: {board or board_key}")
    header_lines.append(f"📦 Файлов ({len(files)}): {', '.join(uniq_tags)}")

    footer_lines = []
    if notes:
        footer_lines.append("")
        for n in notes[-3:]:
            footer_lines.append(f"• {n}")

    file_lines = [""]
    for f in reversed(files):
        rev_part = f" | {f['rev']}" if f.get("rev") else ""
        line = f"• [{f['kind']}{rev_part}] {f['name']}"
        candidate_lines = header_lines + file_lines + [line] + footer_lines
        if len("\n".join(candidate_lines)) > 1024:
            break
        file_lines.append(line)

    return "\n".join(header_lines + file_lines + footer_lines)[:1024]


async def send_file_bytes(bot: Bot, file_meta: dict, raw_bytes: bytes, caption: str | None = None) -> int:
    bio = io.BytesIO(raw_bytes)
    bio.name = file_meta["name"]
    if file_meta["is_photo"]:
        m = await bot.send_photo(chat_id=TARGET_CHANNEL_ID, photo=bio, caption=caption)
    else:
        m = await bot.send_document(
            chat_id=TARGET_CHANNEL_ID,
            document=bio,
            filename=file_meta["name"],
            caption=caption,
        )
    return m.message_id


async def republish_board(bot: Bot, state: dict, board_key: str, current_file: dict, raw_bytes: bytes) -> None:
    entry = state["boards"][board_key]
    for mid in entry.get("tg_msg_ids", []):
        try:
            await bot.delete_message(chat_id=TARGET_CHANNEL_ID, message_id=mid)
        except Exception:
            pass

    caption = build_caption(board_key, entry)
    new_ids: list[int] = []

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

    fresh_id = await send_file_bytes(bot, current_file, raw_bytes, caption=caption if not new_ids else None)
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

        board_raw = (meta.get("board") or "").strip() or extract_board(text, fname)
        model_raw = (meta.get("model") or "").strip()
        if not board_raw and not model_raw:
            continue

        rev_raw = (meta.get("rev") or "").strip().upper() or extract_rev(text, fname)
        board_key = base_board_key(board_raw, model_raw)
        if not board_key:
            continue

        raw_bytes = await msg.download_media(file=bytes)
        if not raw_bytes:
            continue

        digest = sha256_bytes(raw_bytes)
        if digest in seen_hashes:
            continue

        kind = (meta.get("kind") or "").strip()
        if kind not in {"bios", "schematic", "boardview", "measurements", "other"}:
            kind = fallback_kind(fname, text)

        note = (meta.get("note") or "").strip()
        if rev_raw and note and rev_raw.lower() not in note.lower():
            note = f"{note} ({rev_raw})"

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
            "rev": rev_raw,
            "is_photo": is_photo,
            "sha256": digest,
        }
        b_entry["files"].append(file_meta)

        seen_hashes.add(digest)
        state["seen_hashes"].append(digest)
        state["last_ids"][ch_key] = max_id

        await republish_board(bot, state, board_key, file_meta, raw_bytes)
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
    
