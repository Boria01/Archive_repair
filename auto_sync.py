import asyncio
import copy
import datetime
import hashlib
import io
import json
import os
import re
import sys
import time
import traceback
import zipfile
from pathlib import Path

print(f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}Z] auto_sync старт", flush=True)

from google import genai
from google.genai import types
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession


def require_str_env(name: str, default: str | None = None) -> str:
    raw = os.environ.get(name, "").strip()
    if raw:
        return raw
    if default is not None:
        return default
    raise RuntimeError(f"Не задана переменная окружения: {name}")


def require_int_env(name: str, default: int | None = None) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        if default is not None:
            return default
        raise RuntimeError(f"Не задана числовая переменная окружения: {name}")
    try:
        return int(raw)
    except ValueError as e:
        raise RuntimeError(f"Переменная {name} должна быть целым числом, получено: {raw!r}") from e


def require_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise RuntimeError(f"Переменная {name} должна быть числом, получено: {raw!r}") from e


TG_API_ID = require_int_env("TG_API_ID")
TG_API_HASH = require_str_env("TG_API_HASH")
TG_SESSION = require_str_env("TG_SESSION")
GEMINI_API_KEY = require_str_env("GEMINI_API_KEY")
TARGET_CHANNEL_ID = require_int_env("TARGET_CHANNEL_ID", -1005684382147)

ENV_GEMINI_MODELS = os.environ.get("GEMINI_MODELS", "").strip()
STATE_FILE = Path(require_str_env("STATE_FILE", "archive_state_v2.json"))
MAX_MESSAGES_PER_RUN = require_int_env("MAX_MESSAGES_PER_RUN", 100)
MAX_RUNTIME_MIN = require_float_env("MAX_RUNTIME_MIN", 20.0)
MAX_HASH_MB = require_int_env("MAX_HASH_MB", 150)
FLUSH_EVERY = 10
CAPTION_LIMIT = 1024
ALBUM_SIZE = 10
MAX_UNSORTED = 2000

SKIP_MODEL_SUBSTRINGS = (
    "embedding", "imagen", "veo", "tts", "audio", "aqa",
    "image", "computer-use", "pro", "live", "transcribe", "omni", "genie",
    "nano-banana", "deep-research", "robotics", "learnlm", "exp", "preview-tts",
)

FALLBACK_GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash",
]

CHANNELS = [
    "https://t.me/BIOSARCHIVE_PHOTOS",
    "https://t.me/videocard_notebook_resistance",
    "https://t.me/biosarchive",
    "https://t.me/schematicslaptop",
]

KINDS = ("bios", "schematic", "boardview", "measurements", "other")
KIND_ORDER = {k: i for i, k in enumerate(KINDS)}

BIOS_EXT = {".bin", ".rom", ".cap", ".fd", ".wph", ".bio", ".efi", ".ec", ".fl1", ".fl2"}
BV_EXT = {".brd", ".bv", ".fz", ".asc", ".cad", ".tvw", ".bdv", ".cst"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp"}

BOARD_RE = [re.compile(p) for p in (
    r"\b6050A\d{6,8}\b",
    r"\bLA-?(?=[A-Z0-9]*\d)[A-Z0-9]{4,6}\b",
    r"\bNM-?(?=[A-Z0-9]*\d)[A-Z0-9]{3,6}\b",
    r"\bMS-?(?=[A-Z0-9]*\d)[A-Z0-9]{4,5}\b",
    r"\bNB[0-9]{4}[A-Z0-9]*\b",
    r"\bDA0[A-Z0-9]{4,10}\b",
    r"\bEP(?=[A-Z0-9]*\d)[A-Z0-9]{4,10}\b",
)]

REV_RE = [re.compile(p, re.I) for p in (
    r"\b(?:rev(?:ision)?|ver(?:sion)?|v)\s*[-_.:]?\s*([0-9]+(?:\.[0-9]+)?|[a-z][0-9]{1,2})\b",
    r"\b(?:mb|pcb|board)[-_ ]*(?:rev[-_.]?)?([a-z][0-9]{1,2}|[0-9]+(?:\.[0-9]+)?)\b",
)]

SKIP_ATTRS = ("video", "sticker", "voice", "audio", "gif", "video_note")
MODEL_COOLDOWN: dict[str, float] = {}

tg = TelegramClient(
    StringSession(TG_SESSION), TG_API_ID, TG_API_HASH, flood_sleep_threshold=300
)
ai = genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=20000))
GEMINI_MODELS: list[str] = []
TARGET = None


class TransientError(Exception):
    """Временный сбой: останавливаем канал, last_id не двигаем, повторим в следующий раз."""


def log(*a) -> None:
    print(*a, flush=True)


def init_gemini_models() -> list[str]:
    if ENV_GEMINI_MODELS:
        models = [m.strip().removeprefix("models/") for m in ENV_GEMINI_MODELS.split(",") if m.strip()]
        log(f"Использую модели Gemini из ENV: {models}")
        return models

    candidates: list[str] = []
    try:
        for m in ai.models.list():
            name = getattr(m, "name", "") or ""
            clean = name.removeprefix("models/")
            low = clean.lower()
            if not clean:
                continue
            actions = getattr(m, "supported_actions", None) or []
            if actions and "generateContent" not in actions:
                continue
            if not ("gemini" in low or "gemma-3" in low or "gemma-4" in low):
                continue
            if any(bad in low for bad in SKIP_MODEL_SUBSTRINGS):
                continue
            candidates.append(clean)
    except Exception as e:
        log(f"Не удалось получить список моделей через models.list(): {e}")

    def model_rank(name: str) -> tuple[int, str]:
        low = name.lower()
        # Сначала быстрые и дешёвые lite-модели
        if "flash-lite" in low:
            if "latest" in low:
                return (1, name)
            if "preview" in low:
                return (2, name)
            return (0, name)
        # Затем обычные flash-модели (стабильные выше preview)
        if "flash" in low:
            if "latest" in low:
                return (4, name)
            if "preview" in low:
                return (5, name)
            return (3, name)
        if "gemma-4" in low or "gemma-3" in low:
            return (6, name)
        return (7, name)

    # Убираем дубли, сортируем по приоритету
    unique = sorted(set(candidates), key=model_rank)
    if not unique:
        unique = list(FALLBACK_GEMINI_MODELS)
    log(f"Кандидаты моделей Gemini: {unique}")
    return unique


def load_state() -> dict:
    data = {}
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    data.setdefault("last_ids", {})
    data.setdefault("files", {})
    data.setdefault("doc_ids", {})
    data.setdefault("boards", {})
    data.setdefault("unsorted", [])
    return data


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_board(blob: str) -> str:
    blob = blob.upper()
    for pat in BOARD_RE:
        m = pat.search(blob)
        if m:
            return m.group(0)
    return ""


def norm_rev(val: str) -> str:
    val = re.sub(r"[^A-Za-z0-9.]+", "", val or "").upper()
    val = re.sub(r"^(?:REVISION|REV|VERSION|VER)", "", val)
    return f"REV {val}" if val else ""


def extract_rev(blob: str) -> str:
    for pat in REV_RE:
        m = pat.search(blob)
        if m:
            r = norm_rev(m.group(1))
            if r:
                return r
    return ""


def strip_rev_suffix(s: str) -> str:
    return re.sub(r"[-_ ]*(?:REV[-_.]?|VER[-_.]?|MB[-_.]?)[A-Z0-9.]+$", "", s.upper())


def norm_key(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", strip_rev_suffix(s or ""))[:60]


def zip_names(data: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return [n for n in z.namelist() if not n.endswith("/")][:60]
    except Exception:
        return []


def kind_for(name: str, hint: str, inner: list[str]) -> str:
    ext = Path(name).suffix.lower()
    inner_ext = {Path(n).suffix.lower() for n in inner}
    hint = hint if hint in KINDS else "other"
    if ext in BIOS_EXT:
        return "bios"
    if ext in BV_EXT:
        return "boardview"
    if ext == ".pdf":
        return "measurements" if hint == "measurements" else "schematic"
    if ext in IMG_EXT:
        return "measurements" if hint == "measurements" else hint
    if inner_ext & BV_EXT:
        return "boardview"
    if inner_ext & BIOS_EXT:
        return "bios"
    if ".pdf" in inner_ext and hint in ("other", "schematic"):
        return "schematic"
    return hint


def safe_name(name: str, fallback: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" .") or fallback


async def tg_call(fn, *a, timeout_sec: float = 180.0, **kw):
    for attempt in range(2):
        try:
            return await asyncio.wait_for(fn(*a, **kw), timeout=timeout_sec)
        except FloodWaitError as e:
            if e.seconds > 900:
                raise TransientError(f"FloodWait {e.seconds}s")
            log(f"FloodWait {e.seconds}s, жду")
            await asyncio.sleep(e.seconds + 1)
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            if attempt == 1:
                raise TransientError(f"Telegram timeout/error: {type(e).__name__}")
            await asyncio.sleep(2)
    raise TransientError("Telegram недоступен после попыток")


def parse_json_object(raw_text: str) -> dict | None:
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.DOTALL).strip()
    if not txt:
        return None
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    if isinstance(data, list):
        data = data[0] if data else None
    return data if isinstance(data, dict) else None


async def classify(caption: str, names: list[str], channel: str) -> dict:
    prompt = f"""
Разбери пост из канала ремонта ноутбуков и видеокарт. Верни ТОЛЬКО JSON:
{{
  "is_junk_or_request": false,
  "board": "",
  "rev": "",
  "models": [],
  "hint": "other",
  "note": ""
}}
Правила:
- is_junk_or_request: true для просьб помочь/найти дамп/схему/замеры, вопросов, рекламы,
  промо, призывов слать звёзды/ссылки без технического материала.
- board: базовая маркировка платы без ревизии (например "6050A2892401", "LA-1234P", "MS-16GJ").
- rev: ревизия платы или прошивки, если указана ("REV 1.0", "A01"), иначе "".
- models: список моделей ноутбуков/видеокарт/устройств, к которым относится материал.
- hint: одно из bios | schematic | boardview | measurements | other
  (measurements: таблицы/фото замеров сопротивлений, напряжений, диодного режима).
- note: техническая суть до 8 слов, без ссылок и промо.

Канал: {channel}
Файлы: {", ".join(names[:40])}
Текст: {caption[:1500]}
"""
    now = time.monotonic()
    attempted = 0
    bad_json_count = 0

    for m in list(GEMINI_MODELS):
        if MODEL_COOLDOWN.get(m, 0.0) > now:
            continue
        attempted += 1
        kwargs: dict = {"model": m, "contents": prompt}
        if "gemma" not in m.lower():
            kwargs["config"] = types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            )
        try:
            resp = await asyncio.wait_for(
                ai.aio.models.generate_content(**kwargs),
                timeout=15.0,
            )
            data = parse_json_object(resp.text or "")
            if data is not None:
                return data
            bad_json_count += 1
            log(f"Модель {m} вернула невалидный JSON: {(resp.text or '')[:80]!r}")
        except Exception as e:
            err_s = str(e)
            if any(code in err_s for code in ("404", "NOT_FOUND", "400", "INVALID_ARGUMENT", "not supported")):
                log(f"Модель {m} не подходит ({err_s[:80]}) — убираю из списка")
                if m in GEMINI_MODELS:
                    GEMINI_MODELS.remove(m)
                continue
            if any(code in err_s for code in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "504", "DEADLINE_EXCEEDED", "Timeout", "TimeoutError")):
                log(f"Модель {m} недоступна/таймаут ({err_s[:80]}), кулдаун 45 сек")
                MODEL_COOLDOWN[m] = time.monotonic() + 45
                continue
            log(f"Ошибка Gemini на модели {m}: {err_s[:120]}")

    # Если модели отвечали, но выдали кривой JSON — не валим весь канал, отдаём пустой fallback для regex-разбора
    if bad_json_count > 0:
        log("   использую локальный regex-разбор из-за невалидного JSON от Gemini")
        return {"is_junk_or_request": False, "board": "", "rev": "", "models": [], "hint": "other", "note": ""}

    raise TransientError(f"Нет доступных моделей Gemini в этом прогоне (проверено: {attempted})")


def is_candidate(m) -> bool:
    if not (m.document or m.photo):
        return False
    return not any(getattr(m, a, None) for a in SKIP_ATTRS)


async def prepare_item(m, state: dict, run_hashes: set):
    is_photo = bool(m.photo and not m.document)
    doc_key = str(m.document.id) if m.document else None
    if doc_key and doc_key in state["doc_ids"]:
        return None

    raw_name = m.file.name if (m.file and m.file.name) else ""
    name = safe_name(raw_name, f"photo_{m.id}.jpg" if is_photo else f"file_{m.id}")
    size = (m.file.size if m.file and m.file.size else 0)

    data, inner = None, []
    if is_photo or size <= MAX_HASH_MB * 1024 * 1024:
        try:
            data = await tg_call(tg.download_media, m, file=bytes, timeout_sec=180.0)
        except TransientError as e:
            log(f"   пропускаю {name} (msg={m.id}) из-за таймаута скачивания: {e}")
            return None
        if not data:
            return None
        digest = sha256_bytes(data)
        if name.lower().endswith(".zip"):
            inner = zip_names(data)
    else:
        digest = f"tgdoc-{doc_key}-{size}"

    if digest in state["files"]:
        if doc_key:
            state["doc_ids"][doc_key] = digest
        return None
    if digest in run_hashes:
        return None

    return {
        "name": name, "sha": digest, "doc_key": doc_key, "src": m,
        "is_photo": is_photo, "data": data if is_photo else None, "inner": inner,
    }


def build_units(msgs: list) -> list[list]:
    units, cur, gid = [], [], None
    for m in msgs:
        g = m.grouped_id
        if cur and g and g == gid:
            cur.append(m)
            continue
        if cur:
            units.append(cur)
        cur, gid = [m], g
    if cur:
        units.append(cur)
    return units


async def handle_unit(state, ch_key, unit, pending, run_hashes) -> bool:
    """Возвращает True, если единица добавлена в pending (требует публикации до сдвига last_id)."""
    cands = [m for m in unit if is_candidate(m)]
    if not cands:
        return False

    items = []
    for m in cands:
        it = await prepare_item(m, state, run_hashes)
        if it:
            items.append(it)
            run_hashes.add(it["sha"])
    if not items:
        return False

    caption = "\n".join(m.message for m in unit if m.message).strip()
    names = [i["name"] for i in items]
    inner = [n for i in items for n in i["inner"]]

    meta = await classify(caption, names + inner[:30], ch_key)
    if meta.get("is_junk_or_request"):
        for it in items:
            if it["doc_key"]:
                state["doc_ids"][it["doc_key"]] = "junk"
        return False

    blob = " ".join([caption] + names + inner)
    board_raw = (str(meta.get("board") or "").strip().upper()) or extract_board(blob)
    if board_raw and not re.search(r"\d", board_raw):
        board_raw = extract_board(blob)
    models = meta.get("models") or []
    if isinstance(models, str):
        models = [models]
    models = [str(x).strip() for x in models if str(x).strip()][:4]

    key = norm_key(board_raw) if board_raw else ""
    if len(key) < 4 and models:
        key = norm_key(models[0])
    if len(key) < 4:
        existing_unsorted = {(u.get("channel"), u.get("msg_id")) for u in state["unsorted"]}
        for it in items:
            pair = (ch_key, it["src"].id)
            if pair not in existing_unsorted:
                state["unsorted"].append(
                    {"channel": ch_key, "msg_id": it["src"].id, "name": it["name"]}
                )
                existing_unsorted.add(pair)
            if it["doc_key"]:
                state["doc_ids"][it["doc_key"]] = "unsorted"
        if len(state["unsorted"]) > MAX_UNSORTED:
            state["unsorted"] = state["unsorted"][-MAX_UNSORTED:]
        return False

    unit_rev = norm_rev(str(meta.get("rev") or "")) or extract_rev(caption)
    hint = str(meta.get("hint") or "other")
    note = str(meta.get("note") or "").strip()

    p = pending.setdefault(key, {"board": board_raw, "models": [], "notes": [], "items": []})
    for mo in models:
        if mo.lower() not in [x.lower() for x in p["models"]]:
            p["models"].append(mo)
    if note and note not in p["notes"]:
        p["notes"].append(note)
    for it in items:
        it["kind"] = kind_for(it["name"], hint, it["inner"])
        it["rev"] = extract_rev(it["name"]) or unit_rev
        p["items"].append(it)
    return True


def build_caption(key: str, entry: dict, files: list[dict]) -> str:
    kinds: dict[str, int] = {}
    for f in files:
        kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1

    head = []
    if entry["models"]:
        head.append("💻 " + " / ".join(entry["models"][:3]))
    head.append(f"🧩 Плата: {entry.get('board') or key}")
    head.append("📦 Файлов ({}): {}".format(
        len(files), ", ".join(f"{k}×{n}" if n > 1 else k for k, n in kinds.items())
    ))
    head.append(" ".join([f"#{key}"] + [f"#{k}" for k in kinds]))
    for n in entry["notes"][-3:]:
        head.append(f"• {n}")

    lines, base = [], "\n".join(head)
    for i, f in enumerate(files):
        rev = f" | {f['rev']}" if f.get("rev") else ""
        line = f"▫️ [{f['kind']}{rev}] {f['name']}"
        rest = len(files) - i
        if len(base) + sum(len(x) + 1 for x in lines) + len(line) + 30 > CAPTION_LIMIT:
            lines.append(f"…и ещё {rest}")
            break
        lines.append(line)
    return ("\n".join(head + [""] + lines))[:CAPTION_LIMIT]


async def source_file(s: dict, use_media: bool):
    if s["data"] is not None:
        data = s["data"]
    elif use_media and s["src"].media:
        return s["src"].media
    else:
        data = await tg_call(tg.download_media, s["src"], file=bytes, timeout_sec=180.0)
    bio = io.BytesIO(data)
    bio.name = s["meta"]["name"]
    return bio


async def send_chunk(chunk: list[dict], first_caption: str) -> list:
    async def attempt(use_media: bool) -> list:
        files = [await source_file(s, use_media) for s in chunk]
        if len(files) == 1:
            r = await tg_call(tg.send_file, TARGET, files[0], caption=first_caption, force_document=True)
            return [r]
        caps = [first_caption] + [None] * (len(files) - 1) if first_caption else None
        r = await tg_call(tg.send_file, TARGET, files, caption=caps, force_document=True)
        return list(r)

    try:
        return await attempt(True)
    except TransientError:
        raise
    except Exception as e:
        log(f"Отправка по ссылке не удалась ({e}), пробую через байты")
        return await attempt(False)


async def publish_board(state: dict, key: str, pend: dict) -> None:
    entry = copy.deepcopy(state["boards"].get(key)) or {
        "board": "", "models": [], "files": [], "notes": [], "post_ids": []
    }
    if pend["board"] and not entry["board"]:
        entry["board"] = pend["board"]
    for mo in pend["models"]:
        if mo.lower() not in [x.lower() for x in entry["models"]]:
            entry["models"].append(mo)
    entry["models"] = entry["models"][:6]
    for n in pend["notes"]:
        if n not in entry["notes"]:
            entry["notes"].append(n)

    old_ids = list(entry["post_ids"])
    old_by_id = {}
    if old_ids:
        got = await tg_call(tg.get_messages, TARGET, ids=old_ids)
        old_by_id = {m.id: m for m in got if m}

    existing_shas = set()
    send_list = []
    for f in entry["files"]:
        om = old_by_id.get(f.get("msg_id"))
        if om and om.media:
            send_list.append({"meta": f, "src": om, "data": None})
            if f.get("sha"):
                existing_shas.add(f["sha"])
        else:
            log(f"  [{key}] старое сообщение {f.get('msg_id')} пропало, файл {f['name']} убран из карточки")

    for it in pend["items"]:
        if it["sha"] in existing_shas:
            continue
        meta = {"name": it["name"], "kind": it["kind"], "rev": it["rev"], "sha": it["sha"], "msg_id": None}
        send_list.append({"meta": meta, "src": it["src"], "data": it["data"]})
        existing_shas.add(it["sha"])

    send_list.sort(key=lambda s: KIND_ORDER.get(s["meta"]["kind"], 99))

    files_meta = [s["meta"] for s in send_list]
    caption = build_caption(key, entry, files_meta)

    new_ids: list[int] = []
    try:
        for ci in range(0, len(send_list), ALBUM_SIZE):
            chunk = send_list[ci:ci + ALBUM_SIZE]
            cap = caption if ci == 0 else ""
            msgs = await send_chunk(chunk, cap)
            for s, m in zip(chunk, msgs):
                s["meta"]["msg_id"] = m.id
                new_ids.append(m.id)
            await asyncio.sleep(1.5)
    except Exception:
        if new_ids:
            try:
                await tg.delete_messages(TARGET, new_ids)
            except Exception:
                pass
        raise

    if old_ids:
        try:
            await tg_call(tg.delete_messages, TARGET, old_ids)
        except Exception as e:
            log(f"  не удалось удалить старую карточку: {e}")

    entry["files"], entry["post_ids"] = files_meta, new_ids
    state["boards"][key] = entry
    for it in pend["items"]:
        state["files"][it["sha"]] = {"board": key, "name": it["name"]}
        if it["doc_key"]:
            state["doc_ids"][it["doc_key"]] = it["sha"]
    log(f"  [{key}] опубликовано файлов: {len(files_meta)}")


async def resolve_entity(target):
    try:
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)
    except ValueError:
        async for _ in tg.iter_dialogs(limit=200):
            pass
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)


async def process_channel(state: dict, ch_url: str, deadline: float) -> None:
    entity = await resolve_entity(ch_url)
    ch_key = getattr(entity, "username", None) or ch_url
    min_id = int(state["last_ids"].get(ch_key, 0))
    log(f"== {ch_key}, с id {min_id}")

    msgs = [m async for m in tg.iter_messages(
        entity, min_id=min_id, reverse=True, limit=MAX_MESSAGES_PER_RUN)]
    units = build_units(msgs)
    if len(msgs) >= MAX_MESSAGES_PER_RUN and len(units) > 1:
        units = units[:-1]
    log(f"   сообщений: {len(msgs)}, единиц: {len(units)}")

    pending: dict = {}
    run_hashes: set = set()
    committed_id = min_id
    latest_seen_id = min_id
    since_flush = 0
    stop_channel = False

    async def flush() -> None:
        nonlocal since_flush, committed_id
        for key in list(pending.keys()):
            p = pending[key]
            await publish_board(state, key, p)
            del pending[key]
            # Сохраняем промежуточный стейт по опубликованной плате, чтобы не плодить дубли при сбое на следующей
            save_state(state)
            await asyncio.sleep(2)
        since_flush = 0
        committed_id = latest_seen_id
        state["last_ids"][ch_key] = committed_id
        save_state(state)

    for idx, unit in enumerate(units, start=1):
        if idx % 10 == 0:
            log(f"   [{ch_key}] единица {idx}/{len(units)}, в очереди плат: {len(pending)}")
        if time.monotonic() > deadline:
            log("   лимит времени, останавливаюсь")
            stop_channel = True
            break
        try:
            queued = await handle_unit(state, ch_key, unit, pending, run_hashes)
        except TransientError as e:
            log(f"   временный сбой, продолжу в следующий раз: {e}")
            stop_channel = True
            break

        latest_seen_id = max(m.id for m in unit)
        if not pending:
            # Если очередь пустая (пост был мусором/дублем/unsorted), можно сразу двигать курсор
            committed_id = latest_seen_id
            state["last_ids"][ch_key] = committed_id
        elif queued:
            since_flush += 1

        if since_flush >= FLUSH_EVERY:
            try:
                await flush()
            except TransientError as e:
                log(f"   временный сбой при публикации: {e}")
                stop_channel = True
                break
            except Exception as e:
                log(f"   сбой публикации: {e}")
                stop_channel = True
                break

    if not stop_channel and pending:
        try:
            await flush()
        except Exception as e:
            log(f"   сбой финальной публикации: {e}")

    state["last_ids"][ch_key] = committed_id
    save_state(state)


async def main() -> None:
    global TARGET, GEMINI_MODELS
    state = load_state()
    GEMINI_MODELS = init_gemini_models()
    deadline = time.monotonic() + MAX_RUNTIME_MIN * 60

    await tg.connect()
    try:
        if not await tg.is_user_authorized():
            sys.exit("TG_SESSION невалидна: сгенерируйте её заново")
        TARGET = await resolve_entity(TARGET_CHANNEL_ID)

        for ch in CHANNELS:
            if time.monotonic() > deadline:
                break
            try:
                await process_channel(state, ch, deadline)
            except Exception:
                log(f"Ошибка в канале {ch}:\n{traceback.format_exc()}")
    finally:
        save_state(state)
        await tg.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
