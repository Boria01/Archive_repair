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

import requests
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

_raw_models = (
    os.environ.get("GEMINI_MODELS")
    or os.environ.get("GEMINI_MODEL")
    or "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.6-flash,gemini-3.8-flash,gemini-4-hydrogen"
)
GEMINI_MODELS = [m.strip().removeprefix("models/") for m in _raw_models.split(",") if m.strip()]

TARGET_CHANNEL_ID = require_int_env("TARGET_CHANNEL_ID", -1005684382147)

STATE_FILE = Path(require_str_env("STATE_FILE", "archive_state_v2.json"))
MAX_MESSAGES_PER_RUN = require_int_env("MAX_MESSAGES_PER_RUN", 300)
MAX_RUNTIME_MIN = require_float_env("MAX_RUNTIME_MIN", 24.0)
MAX_HASH_MB = require_int_env("MAX_HASH_MB", 50)
FLUSH_EVERY = 35
CAPTION_LIMIT = 1024
ALBUM_SIZE = 10
MAX_UNSORTED = 2000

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

BOARD_PATTERNS: list[tuple[re.Pattern, callable]] = [
    (re.compile(r"\b6050A\d{6,8}\b", re.I), lambda m: m.group(0).upper()),
    (re.compile(r"\bLA[-\s_]?([A-Z0-9]{4,6})\b", re.I), lambda m: f"LA-{m.group(1).upper()}"),
    (re.compile(r"\bNM[-\s_]?([A-Z0-9]{3,6})\b", re.I), lambda m: f"NM-{m.group(1).upper()}"),
    (re.compile(r"\bMS[-\s_]?([A-Z0-9]{4,5})\b", re.I), lambda m: f"MS-{m.group(1).upper()}"),
    (re.compile(r"\bDA0[A-Z0-9]{4,10}\b", re.I), lambda m: m.group(0).upper()),
    (re.compile(r"\b6-71-([A-Z0-9]{4,6})(?:-[A-Z0-9]{2,4})?\b", re.I), lambda m: f"6-71-{m.group(1).upper()}"),
    (re.compile(r"\b48\.[0-9A-Z]{4,6}\.[0-9A-Z]{3}\b", re.I), lambda m: m.group(0).upper()),
    (re.compile(r"\bNB[0-9]{4}[A-Z0-9]{0,4}\b", re.I), lambda m: m.group(0).upper()),
    (re.compile(r"\bEP(?=[A-Z0-9]*\d)[A-Z0-9]{4,10}\b", re.I), lambda m: m.group(0).upper()),
]

REV_RE = [re.compile(p, re.I) for p in (
    r"\b(?:rev(?:ision)?|ver(?:sion)?|v)\s*[-_.:]?\s*([0-9]+(?:\.[0-9]+)?|[a-z][0-9]{1,2})\b",
    r"\b(?:mb|pcb|board)[-_ ]*(?:rev[-_.]?)?([a-z][0-9]{1,2}|[0-9]+(?:\.[0-9]+)?)\b",
    r"-(?:mb|uma|dis)-([a-z][0-9]{1,2})\b",
)]

JUNK_RE = re.compile(
    r"(?:помогите\s+найти|ищу\s+(?:дамп|схему|boardview|боардвью|прошивку)|кто\s+богат|поделитесь\s+(?:дампом|схемой)|куплю|продам)",
    re.I,
)

SKIP_ATTRS = ("video", "sticker", "voice", "audio", "gif", "video_note")
MODEL_COOLDOWN: dict[str, float] = {}

CLASSIFY_SYSTEM_PROMPT = (
    "Разбери пост из канала ремонта ноутбуков и видеокарт. Верни ТОЛЬКО компактный JSON в одну строку:\n"
    '{"is_junk_or_request":false,"board":"","rev":"","models":[],"hint":"other","note":""}\n'
    "Правила: is_junk_or_request=true для просьб найти дамп/схему, вопросов, рекламы. "
    "board=маркировка платы без ревизии (6050A2892401, LA-1234P, NM-D011, MS-16GJ, DA0P5HMB6E0). "
    "rev=ревизия (REV 1.0, A01) или пусто. models=до 3 моделей устройств. "
    "hint=bios|schematic|boardview|measurements|other. note=суть до 6 слов."
)

tg = TelegramClient(
    StringSession(TG_SESSION), TG_API_ID, TG_API_HASH, flood_sleep_threshold=300
)
TARGET = None


class TransientError(Exception):
    """Временный сбой: останавливаем канал, last_id не двигаем, повторим в следующий раз."""


def log(*a) -> None:
    print(*a, flush=True)


def strip_rev_suffix(s: str) -> str:
    s = s.upper().strip()
    s = re.sub(r"[-_ ]*(?:REV[-_.]?|VER[-_.]?|MB[-_.]?|PCB[-_.]?)[A-Z0-9.]+$", "", s)
    return s


def canonical_board(raw: str) -> tuple[str, str]:
    if not raw:
        return "", ""
    cleaned = strip_rev_suffix(raw)
    for pat, fmt in BOARD_PATTERNS:
        m = pat.search(cleaned)
        if m:
            disp = fmt(m)
            key = re.sub(r"[^A-Z0-9]+", "", disp)[:60]
            if len(key) >= 4 and re.search(r"\d", key):
                return key, disp

    disp = re.sub(r"\s+", "-", cleaned)
    disp = re.sub(r"[^A-Z0-9.-]+", "", disp).strip("-.")
    key = re.sub(r"[^A-Z0-9]+", "", disp)[:60]
    if len(key) >= 4 and re.search(r"\d", key):
        return key, disp
    return "", ""


def extract_board(blob: str) -> tuple[str, str]:
    for pat, fmt in BOARD_PATTERNS:
        m = pat.search(blob)
        if m:
            disp = fmt(m)
            key = re.sub(r"[^A-Z0-9]+", "", disp)[:60]
            if len(key) >= 4 and re.search(r"\d", key):
                return key, disp
    return "", ""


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


def norm_filename_sig(name: str, size: int) -> str:
    stem = Path(name).stem.lower()
    ext = Path(name).suffix.lower()
    stem = re.sub(r"\(\d+\)$", "", stem)
    stem = re.sub(r"[^a-zа-я0-9]+", "", stem)
    return f"{stem}{ext}:{size}"


def load_state() -> dict:
    data = {}
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    data.setdefault("last_ids", {})
    data.setdefault("files", {})
    data.setdefault("file_sigs", {})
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


async def tg_call(fn, *a, timeout_sec: float = 120.0, **kw):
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
            await asyncio.sleep(1.5)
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


def call_gemini_sync(system_prompt: str, user_text: str, max_tokens: int = 600) -> str | None:
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": max_tokens,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    now = time.monotonic()
    for model in list(GEMINI_MODELS):
        if MODEL_COOLDOWN.get(model, 0.0) > now:
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=8)
            if r.status_code == 200:
                parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                return "".join(p.get("text", "") for p in parts).strip()
            if r.status_code == 404:
                log(f"Модель {model} вернула 404 — убираю из списка")
                if model in GEMINI_MODELS:
                    GEMINI_MODELS.remove(model)
                continue
            if r.status_code == 400 and "thinkingBudget" in r.text:
                payload["generationConfig"].pop("thinkingConfig", None)
                r = requests.post(url, headers=headers, json=payload, timeout=8)
                if r.status_code == 200:
                    parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    return "".join(p.get("text", "") for p in parts).strip()
            if r.status_code in (429, 500, 502, 503, 504):
                log(f"Модель {model}: HTTP {r.status_code}, пауза 90с")
                MODEL_COOLDOWN[model] = time.monotonic() + 90
                continue
            log(f"Ошибка Gemini ({model}) HTTP {r.status_code}: {r.text[:120]}")
        except Exception as e:
            log(f"Таймаут/ошибка Gemini ({model}): {type(e).__name__}, пауза 60с")
            MODEL_COOLDOWN[model] = time.monotonic() + 60

    return None


async def classify(caption: str, names: list[str], channel: str) -> dict:
    user_text = (
        f"Канал: {channel}\n"
        f"Файлы: {', '.join(names[:40])}\n"
        f"Текст: {caption[:1200]}"
    )
    raw = await asyncio.to_thread(call_gemini_sync, CLASSIFY_SYSTEM_PROMPT, user_text, 600)
    if raw:
        data = parse_json_object(raw)
        if data is not None:
            return data
        log(f"Gemini вернула невалидный JSON: {raw[:80]!r}")

    return {"is_junk_or_request": False, "board": "", "rev": "", "models": [], "hint": "other", "note": ""}


def is_candidate(m) -> bool:
    if not (m.document or m.photo):
        return False
    return not any(getattr(m, a, None) for a in SKIP_ATTRS)


async def prepare_item(m, state: dict, run_hashes: set, run_sigs: set):
    is_photo = bool(m.photo and not m.document)
    doc_key = str(m.document.id) if m.document else None
    if doc_key and doc_key in state["doc_ids"]:
        return None

    raw_name = m.file.name if (m.file and m.file.name) else ""
    name = safe_name(raw_name, f"photo_{m.id}.jpg" if is_photo else f"file_{m.id}")
    size = (m.file.size if m.file and m.file.size else 0)

    sig = norm_filename_sig(name, size) if (not is_photo and raw_name and size > 0) else ""
    if sig and (sig in state["file_sigs"] or sig in run_sigs):
        if doc_key:
            state["doc_ids"][doc_key] = state["file_sigs"].get(sig, "dup_sig")
        return None

    data, inner = None, []
    if is_photo or (0 < size <= MAX_HASH_MB * 1024 * 1024):
        try:
            data = await tg_call(tg.download_media, m, file=bytes, timeout_sec=90.0)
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

    if digest in state["files"] or digest in run_hashes:
        if doc_key:
            state["doc_ids"][doc_key] = digest
        if sig:
            state["file_sigs"][sig] = digest
        return None

    return {
        "name": name,
        "size": size,
        "sig": sig,
        "sha": digest,
        "doc_key": doc_key,
        "src": m,
        "is_photo": is_photo,
        "data": data if is_photo else None,
        "inner": inner,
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


async def handle_unit(state, ch_key, unit, pending, run_hashes, run_sigs) -> bool:
    cands = [m for m in unit if is_candidate(m)]
    if not cands:
        return False

    items = []
    for m in cands:
        it = await prepare_item(m, state, run_hashes, run_sigs)
        if it:
            items.append(it)
            run_hashes.add(it["sha"])
            if it["sig"]:
                run_sigs.add(it["sig"])
    if not items:
        return False

    caption = "\n".join(m.message for m in unit if m.message).strip()
    names = [i["name"] for i in items]
    inner = [n for i in items for n in i["inner"]]
    blob = " ".join([caption] + names + inner)

    if caption and JUNK_RE.search(caption) and len(caption) < 400:
        for it in items:
            if it["doc_key"]:
                state["doc_ids"][it["doc_key"]] = "junk"
        return False

    local_key, local_disp = extract_board(blob)
    if local_key:
        meta = {
            "is_junk_or_request": False,
            "board": local_disp,
            "rev": extract_rev(blob),
            "models": [],
            "hint": "other",
            "note": "",
        }
    else:
        meta = await classify(caption, names + inner[:30], ch_key)
        if meta.get("is_junk_or_request"):
            for it in items:
                if it["doc_key"]:
                    state["doc_ids"][it["doc_key"]] = "junk"
            return False

    ai_key, ai_disp = canonical_board(str(meta.get("board") or ""))
    key = local_key or ai_key
    board_disp = local_disp or ai_disp

    models = meta.get("models") or []
    if isinstance(models, str):
        models = [models]
    models = [str(x).strip() for x in models if str(x).strip()][:4]

    if not key and models:
        key, board_disp = canonical_board(models[0])

    if not key:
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

    p = pending.setdefault(key, {"board": board_disp, "models": [], "notes": [], "items": []})
    if board_disp and len(board_disp) > len(p["board"]):
        p["board"] = board_disp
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
        data = await tg_call(tg.download_media, s["src"], file=bytes, timeout_sec=120.0)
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


async def publish_board(state: dict, key: str, pend: dict, extra_delete_ids: list[int] | None = None) -> None:
    entry = copy.deepcopy(state["boards"].get(key)) or {
        "board": "", "models": [], "files": [], "notes": [], "post_ids": []
    }
    if pend["board"] and (not entry["board"] or len(pend["board"]) > len(entry["board"])):
        entry["board"] = pend["board"]
    for mo in pend["models"]:
        if mo.lower() not in [x.lower() for x in entry["models"]]:
            entry["models"].append(mo)
    entry["models"] = entry["models"][:6]
    for n in pend["notes"]:
        if n not in entry["notes"]:
            entry["notes"].append(n)

    old_ids = list(dict.fromkeys(entry["post_ids"] + (extra_delete_ids or [])))
    old_by_id = {}
    if old_ids:
        got = await tg_call(tg.get_messages, TARGET, ids=old_ids)
        old_by_id = {m.id: m for m in got if m}

    existing_shas = set()
    existing_sigs = set()
    send_list = []

    for f in entry["files"]:
        om = old_by_id.get(f.get("msg_id"))
        if om and om.media:
            f_sha = f.get("sha")
            f_sig = f.get("sig") or (norm_filename_sig(f["name"], f["size"]) if f.get("size") else "")
            if (f_sha and f_sha in existing_shas) or (f_sig and f_sig in existing_sigs):
                continue
            send_list.append({"meta": f, "src": om, "data": None})
            if f_sha:
                existing_shas.add(f_sha)
            if f_sig:
                existing_sigs.add(f_sig)
        else:
            log(f"  [{key}] старое сообщение {f.get('msg_id')} пропало, файл {f['name']} убран из карточки")

    for it in pend["items"]:
        if it["sha"] in existing_shas or (it["sig"] and it["sig"] in existing_sigs):
            continue
        meta = {
            "name": it["name"],
            "size": it["size"],
            "sig": it["sig"],
            "kind": it["kind"],
            "rev": it["rev"],
            "sha": it["sha"],
            "msg_id": None,
        }
        send_list.append({"meta": meta, "src": it["src"], "data": it["data"]})
        existing_shas.add(it["sha"])
        if it["sig"]:
            existing_sigs.add(it["sig"])

    if not send_list:
        return

    send_list.sort(key=lambda s: (
        KIND_ORDER.get(s["meta"]["kind"], 99),
        s["meta"].get("rev") or "",
        s["meta"]["name"].lower(),
    ))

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
            await asyncio.sleep(0.4)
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
        if it["sig"]:
            state["file_sigs"][it["sig"]] = it["sha"]
        if it["doc_key"]:
            state["doc_ids"][it["doc_key"]] = it["sha"]
    log(f"  [{key}] опубликовано файлов: {len(files_meta)}")


async def cleanup_and_merge_target_channel(state: dict, deadline: float) -> None:
    """
    Сканирует уже опубликованные посты в целевом канале, находит разрозненные дубли одной платы
    и повторяющиеся файлы, пересобирает всё в один чистый пост на плату и удаляет старые дубли.
    """
    log("== Проверка и склейка дублей в целевом канале...")
    all_msgs = [m async for m in tg.iter_messages(TARGET, reverse=True, limit=2000)]
    if not all_msgs:
        return

    units = build_units(all_msgs)
    grouped: dict[str, dict] = {}
    orphans_to_delete: list[int] = []

    for unit in units:
        if time.monotonic() > deadline:
            break
        media_msgs = [m for m in unit if (m.document or m.photo)]
        if not media_msgs:
            continue

        caption = "\n".join(m.message for m in unit if m.message).strip()
        names = [safe_name(m.file.name, f"file_{m.id}") if (m.file and m.file.name) else f"photo_{m.id}.jpg" for m in media_msgs]
        blob = " ".join([caption] + names)

        key, disp = extract_board(blob)
        if not key:
            # Пробуем вытащить из строки "🧩 Плата: ..."
            m_board = re.search(r"Плата:\s*([A-Z0-9._-]+)", caption, re.I)
            if m_board:
                key, disp = canonical_board(m_board.group(1))
        if not key:
            continue

        g = grouped.setdefault(key, {
            "board": disp,
            "models": [],
            "notes": [],
            "units": [],
            "msg_ids": [],
            "items": [],
            "sigs": set(),
        })
        if disp and len(disp) > len(g["board"]):
            g["board"] = disp
        g["units"].append(unit)
        g["msg_ids"].extend(m.id for m in unit)

        # Вытаскиваем модели и заметки из старой шапки
        for line in caption.splitlines():
            line_s = line.strip()
            if line_s.startswith("💻 "):
                for mo in line_s[2:].split("/"):
                    mo = mo.strip()
                    if mo and mo.lower() not in [x.lower() for x in g["models"]]:
                        g["models"].append(mo)
            elif line_s.startswith("• "):
                note = line_s[2:].strip()
                if note and note not in g["notes"]:
                    g["notes"].append(note)

        for m in media_msgs:
            is_photo = bool(m.photo and not m.document)
            raw_name = m.file.name if (m.file and m.file.name) else ""
            name = safe_name(raw_name, f"photo_{m.id}.jpg" if is_photo else f"file_{m.id}")
            size = (m.file.size if m.file and m.file.size else 0)
            sig = norm_filename_sig(name, size) if (not is_photo and raw_name and size > 0) else ""

            if sig and sig in g["sigs"]:
                continue
            if sig:
                g["sigs"].add(sig)

            g["items"].append({
                "name": name,
                "size": size,
                "sig": sig,
                "sha": f"chan-{m.id}-{size}",
                "doc_key": str(m.document.id) if m.document else None,
                "src": m,
                "is_photo": is_photo,
                "data": None,
                "inner": [],
                "kind": kind_for(name, "other", []),
                "rev": extract_rev(name) or extract_rev(caption),
            })

    # Удаляем старые ключи из state["boards"], которые слились в канонический key
    new_boards_state: dict = {}
    for old_k, old_entry in state["boards"].items():
        ck, cdisp = canonical_board(old_entry.get("board") or old_k)
        if not ck:
            new_boards_state[old_k] = old_entry
            continue
        if ck not in grouped:
            old_entry["board"] = cdisp or old_entry.get("board") or ck
            new_boards_state[ck] = old_entry

    merged_count = 0
    for key, g in grouped.items():
        if time.monotonic() > deadline:
            break
        # Перепубликуем только если по плате было больше 1 поста в канале или внутри поста были дубли файлов
        total_raw_media = sum(len([m for m in u if (m.document or m.photo)]) for u in g["units"])
        has_dup_posts = len(g["units"]) > 1
        has_dup_files = len(g["items"]) < total_raw_media

        if has_dup_posts or has_dup_files:
            log(f"   [{key}] склейка: постов было {len(g['units'])}, файлов {total_raw_media} -> {len(g['items'])}")
            state["boards"].pop(key, None)
            pend = {
                "board": g["board"],
                "models": g["models"],
                "notes": g["notes"],
                "items": g["items"],
            }
            try:
                await publish_board(state, key, pend, extra_delete_ids=g["msg_ids"])
                merged_count += 1
                await asyncio.sleep(0.8)
            except Exception as e:
                log(f"   [{key}] ошибка склейки: {e}")
        else:
            # Актуализируем запись в state["boards"] под канонический ключ
            state["boards"][key] = {
                "board": g["board"],
                "models": g["models"][:6],
                "notes": g["notes"][-3:],
                "files": [
                    {
                        "name": it["name"],
                        "size": it["size"],
                        "sig": it["sig"],
                        "kind": it["kind"],
                        "rev": it["rev"],
                        "sha": it["sha"],
                        "msg_id": it["src"].id,
                    }
                    for it in g["items"]
                ],
                "post_ids": g["msg_ids"],
            }

    # Чистим старые неканонические ключи из state["boards"]
    for k in list(state["boards"].keys()):
        ck, _ = canonical_board(k)
        if ck and ck != k and ck in state["boards"]:
            del state["boards"][k]

    save_state(state)
    log(f"== Склейка завершена, объединено плат: {merged_count}")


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
    run_sigs: set = set()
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
            await asyncio.sleep(0.6)
        since_flush = 0
        committed_id = latest_seen_id
        state["last_ids"][ch_key] = committed_id
        save_state(state)

    for idx, unit in enumerate(units, start=1):
        if idx % 20 == 0:
            log(f"   [{ch_key}] единица {idx}/{len(units)}, в очереди плат: {len(pending)}")
        if time.monotonic() > deadline:
            log("   лимит времени, останавливаюсь")
            stop_channel = True
            break
        try:
            queued = await handle_unit(state, ch_key, unit, pending, run_hashes, run_sigs)
        except TransientError as e:
            log(f"   временный сбой, продолжу в следующий раз: {e}")
            stop_channel = True
            break

        latest_seen_id = max(m.id for m in unit)
        if not pending:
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
    global TARGET
    state = load_state()
    log(f"Модели Gemini: {GEMINI_MODELS}")
    deadline = time.monotonic() + MAX_RUNTIME_MIN * 60

    await tg.connect()
    try:
        if not await tg.is_user_authorized():
            sys.exit("TG_SESSION невалидна: сгенерируйте её заново")
        TARGET = await resolve_entity(TARGET_CHANNEL_ID)

        # Сначала автоматически склеиваем дубли постов и файлов в целевом канале
        await cleanup_and_merge_target_channel(state, deadline)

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
