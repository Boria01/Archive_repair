import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path
from telegram import Bot, Update
from google import genai

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
TARGET_CHANNEL_ID = os.environ.get("TARGET_CHANNEL_ID", "-1005684382147").strip()
MODEL_NAME = "gemini-3-flash-preview"
DB_PATH = Path("archive.sqlite")

ai = genai.Client(api_key=GEMINI_API_KEY)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS boards (
            board_key TEXT PRIMARY KEY,
            model TEXT,
            board TEXT,
            msg_ids_json TEXT,
            files_json TEXT,
            notes_json TEXT
        )
    """)
    conn.commit()
    return conn


def get_offset(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT v FROM meta WHERE k = 'last_update_id'").fetchone()
    if not row or not row[0]:
        return None
    return int(row[0]) + 1


def set_last_update_id(conn: sqlite3.Connection, update_id: int) -> None:
    conn.execute(
        "INSERT INTO meta (k, v) VALUES ('last_update_id', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (str(update_id),),
    )
    conn.commit()


def norm_key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", (s or "").upper()).strip("_")[:80]


def norm_search(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", (s or "").upper())


async def parse_item(text: str, filename: str) -> dict:
    prompt = f"""
Разбери сообщение из архива ремонта ноутбуков и видеокарт.
Верни ТОЛЬКО валидный JSON без markdown:
{{
  "is_junk_or_request": false,
  "board": "",
  "model": "",
  "kind": "other",
  "note": ""
}}
Правила:
- "is_junk_or_request": true — если это просьба о помощи/поиске схемы/дампа/замеров, вопрос, пустой текст без полезной информации или реклама/призывы (#Stars, ссылки-приглашения).
- "board": маркировка платы, чипа или платформы (например "6050A2892401-MB-A01", "MS-16GJ", "NB6590B", "SRVFG", "SRQAL").
- "model": модель устройства, процессора или видеокарты.
- "kind": строго одно из ["bios", "schematic", "boardview", "measurements", "other"].
- "note": краткая техническая суть до 8 слов (без ссылок и промо).

Имя файла: {filename}
Текст: {text[:1500]}
"""
    resp = await ai.aio.models.generate_content(model=MODEL_NAME, contents=prompt)
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resp.text or "").strip(), flags=re.S)
    return json.loads(raw)


def build_caption(board_key: str, model: str, board: str, files: list[dict], notes: list[str]) -> str:
    kinds = sorted({f["kind"] for f in files})
    lines = []
    if model:
        lines.append(f"💻 Модель: {model}")
    lines.append(f"🧩 Плата: {board or board_key}")
    lines.append(f"📦 Состав ({len(files)}): {', '.join(kinds)}")
    lines.append("")
    for f in files[-15:]:
        lines.append(f"• [{f['kind']}] {f['name']}")
    if notes:
        lines.append("")
        for n in notes[-4:]:
            lines.append(f"• {n}")
    return "\n".join(lines)[:1024]


async def upsert_board(
    bot: Bot,
    conn: sqlite3.Connection,
    dest_chat_id: str | int,
    board_key: str,
    model_in: str,
    board_in: str,
    new_file: dict | None,
    note_in: str,
) -> list[dict]:
    row = conn.execute(
        "SELECT model, board, msg_ids_json, files_json, notes_json FROM boards WHERE board_key = ?",
        (board_key,),
    ).fetchone()

    cur_model = model_in or (row[0] if row else "") or ""
    cur_board = board_in or (row[1] if row else "") or ""
    old_ids: list[int] = json.loads(row[2]) if (row and row[2]) else []
    files: list[dict] = json.loads(row[3]) if (row and row[3]) else []
    notes: list[str] = json.loads(row[4]) if (row and row[4]) else []

    if new_file and not any(x.get("file_id") == new_file["file_id"] for x in files):
        files.append(new_file)
    if note_in and note_in not in notes:
        notes.append(note_in)

    for mid in old_ids:
        try:
            await bot.delete_message(chat_id=dest_chat_id, message_id=mid)
        except Exception:
            pass

    caption = build_caption(board_key, cur_model, cur_board, files, notes)
    sent_ids: list[int] = []

    if files:
        first = files[0]
        if first["is_photo"]:
            m = await bot.send_photo(chat_id=dest_chat_id, photo=first["file_id"], caption=caption)
        else:
            m = await bot.send_document(chat_id=dest_chat_id, document=first["file_id"], caption=caption)
        sent_ids.append(m.message_id)

        for extra in files[1:]:
            if extra["is_photo"]:
                m2 = await bot.send_photo(chat_id=dest_chat_id, photo=extra["file_id"])
            else:
                m2 = await bot.send_document(chat_id=dest_chat_id, document=extra["file_id"])
            sent_ids.append(m2.message_id)
    else:
        m = await bot.send_message(chat_id=dest_chat_id, text=caption)
        sent_ids.append(m.message_id)

    conn.execute(
        """
        INSERT INTO boards (board_key, model, board, msg_ids_json, files_json, notes_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(board_key) DO UPDATE SET
            model=excluded.model,
            board=excluded.board,
            msg_ids_json=excluded.msg_ids_json,
            files_json=excluded.files_json,
            notes_json=excluded.notes_json
        """,
        (
            board_key,
            cur_model,
            cur_board,
            json.dumps(sent_ids, ensure_ascii=False),
            json.dumps(files, ensure_ascii=False),
            json.dumps(notes, ensure_ascii=False),
        ),
    )
    conn.commit()
    return files


async def process_update(bot: Bot, conn: sqlite3.Connection, upd: Update) -> None:
    msg = upd.effective_message
    if not msg:
        return

    text = msg.caption or msg.text or ""
    has_doc = bool(msg.document)
    has_photo = bool(msg.photo)
    dest_chat: str | int = int(TARGET_CHANNEL_ID) if TARGET_CHANNEL_ID.lstrip("-").isdigit() else (TARGET_CHANNEL_ID or msg.chat_id)

    # Текстовый поисковый запрос по маркировке/модели
    if not has_doc and not has_photo:
        if text.strip().startswith("/"):
            return
        q = norm_search(text)
        if not q:
            return
        rows = conn.execute("SELECT board_key, model, board, msg_ids_json, files_json FROM boards").fetchall()
        matched = []
        for bkey, model, board, mids_j, files_j in rows:
            hay = norm_search(f"{bkey} {model or ''} {board or ''}")
            if q in hay:
                matched.append((bkey, model, board, json.loads(mids_j or "[]"), json.loads(files_j or "[]")))

        if not matched:
            await bot.send_message(chat_id=msg.chat_id, text=f"Не найдено: {text.strip()}")
            return

        for bkey, model, board, mids, files in matched[:5]:
            summary = [f"🧩 {board or bkey}" + (f" ({model})" if model else "")]
            for f in files:
                summary.append(f"• [{f['kind']}] {f['name']}")
            await bot.send_message(chat_id=msg.chat_id, text="\n".join(summary))
            for mid in mids:
                try:
                    await bot.copy_message(chat_id=msg.chat_id, from_chat_id=dest_chat, message_id=mid)
                except Exception:
                    pass
        return

    # Файл или фото с замерами
    if has_doc:
        file_id = msg.document.file_id
        fname = msg.document.file_name or "document"
        is_photo = False
    else:
        file_id = msg.photo[-1].file_id
        fname = f"photo_{msg.message_id}.jpg"
        is_photo = True

    try:
        meta = await parse_item(text, fname)
    except Exception:
        return

    if meta.get("is_junk_or_request"):
        return

    board_raw = (meta.get("board") or "").strip()
    model_raw = (meta.get("model") or "").strip()
    kind = (meta.get("kind") or "other").strip()
    note = (meta.get("note") or "").strip()
    board_key = norm_key(board_raw or model_raw) or "UNSORTED"

    files = await upsert_board(
        bot=bot,
        conn=conn,
        dest_chat_id=dest_chat,
        board_key=board_key,
        model_in=model_raw,
        board_in=board_raw,
        new_file={"file_id": file_id, "name": fname, "kind": kind, "is_photo": is_photo},
        note_in=note,
    )
    if msg.chat_id != dest_chat:
        await bot.send_message(chat_id=msg.chat_id, text=f"✅ {board_key}: файлов в пакете — {len(files)}")


async def main() -> None:
    conn = get_db()
    bot = Bot(token=BOT_TOKEN)
    async with bot:
        await bot.delete_webhook(drop_pending_updates=False)
        offset = get_offset(conn)
        while True:
            updates = await bot.get_updates(offset=offset, timeout=10, limit=100)
            if not updates:
                break
            for upd in updates:
                await process_update(bot, conn, upd)
                set_last_update_id(conn, upd.update_id)
                offset = upd.update_id + 1


if __name__ == "__main__":
    asyncio.run(main())
      
