import asyncio
import copy
import datetime
import hashlib
import io
import json
import os
import random
import re
import sys
import time
import traceback
import zipfile
from pathlib import Path

print(f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] auto_sync старт", flush=True)

import requests
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession


# ------------------------------------------------------------------ конфиг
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

DEFAULT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemma-4-31b-it",
]

TARGET_CHANNEL_ID = require_int_env("TARGET_CHANNEL_ID", -1005684382147)
STATE_FILE = Path(require_str_env("STATE_FILE", "archive_state_v2.json"))
MAX_MESSAGES_PER_RUN = require_int_env("MAX_MESSAGES_PER_RUN", 300)
MAX_RUNTIME_MIN = require_float_env("MAX_RUNTIME_MIN", 24.0)
FULL_HASH_MB = require_int_env("FULL_HASH_MB", 64)          # до этого размера хэш по всему содержимому
AI_TIMEOUT = require_int_env("AI_TIMEOUT", 60)              # сек на один HTTP-ответ Gemini
MAX_AI_ATTEMPTS = require_int_env("MAX_AI_ATTEMPTS", 12)    # попыток на один запрос по кругу моделей
AI_MIN_INTERVAL = require_float_env("AI_MIN_INTERVAL", 3.5) # мин. пауза между успешными запросами (сек)
CLEANUP_MODE = require_str_env("CLEANUP_MODE", "off").lower()  # off | dry | apply
ORPHAN_SCAN = require_int_env("ORPHAN_SCAN", 2000)
AI_BATCH_SIZE = require_int_env("AI_BATCH_SIZE", 50)        # постов за один запрос к Gemini
FLUSH_EVERY = 40
CAPTION_LIMIT = 1024
ALBUM_SIZE = 10
MAX_UNSORTED = 2000
MB = 1024 * 1024
PART_BYTES = 1024 * 1024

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

# Границы через lookaround, а не \b: "_" считается символом слова, и "LA-1234P_rev1.bin" не находился бы.
_B0 = r"(?<![A-Z0-9])"
_B1 = r"(?![A-Z0-9])"

# (regex, форматтер, номер группы, в которой обязана быть цифра | None). Порядок = приоритет.
BOARD_PATTERNS: list[tuple] = [
    (re.compile(_B0 + r"6050A\d{6,8}" + _B1), lambda m: m.group(0), None),
    (re.compile(_B0 + r"LA[-_]?([A-Z0-9]{4,6})" + _B1), lambda m: f"LA-{m.group(1)}", 1),
    (re.compile(_B0 + r"NM[-_]?([A-Z0-9]{3,6})" + _B1), lambda m: f"NM-{m.group(1)}", 1),
    (re.compile(_B0 + r"MS-([A-Z0-9]{4,5})" + _B1), lambda m: f"MS-{m.group(1)}", 1),
    (re.compile(_B0 + r"DA0[A-Z0-9]{4,10}" + _B1), lambda m: m.group(0), None),
    (re.compile(_B0 + r"6-71-([A-Z0-9]{4,6})(?:-[A-Z0-9]{2,4})?" + _B1), lambda m: f"6-71-{m.group(1)}", None),
    (re.compile(_B0 + r"48\.[0-9A-Z]{4,6}\.[0-9A-Z]{3}" + _B1), lambda m: m.group(0), None),
    (re.compile(_B0 + r"NB[0-9]{4}[A-Z0-9]{0,4}" + _B1), lambda m: m.group(0), None),
    (re.compile(_B0 + r"EP(?=[A-Z0-9]*\d)[A-Z0-9]{4,10}" + _B1), lambda m: m.group(0), None),
]

REV_RE = [re.compile(p, re.I) for p in (
    r"\b(?:rev(?:ision)?|ver(?:sion)?|v)\s*[-_.:]?\s*([0-9]+(?:\.[0-9]+)?|[a-z][0-9]{1,2})\b",
    r"\b(?:mb|pcb|board)[-_ ]*(?:rev[-_.]?)?([a-z][0-9]{1,2}|[0-9]+(?:\.[0-9]+)?)\b",
    r"-(?:mb|uma|dis)-([a-z][0-9]{1,2})\b",
)]

BRAND_RE = re.compile(
    r"\b(?:LENOVO|HP|HEWLETT|PACKARD|DELL|ASUS|ACER|MSI|APPLE|SAMSUNG|TOSHIBA|SONY|HUAWEI|XIAOMI|"
    r"GIGABYTE|NVIDIA|GEFORCE|AMD|RADEON|INTEL|LAPTOP|NOTEBOOK|SERIES)\b"
)

SKIP_ATTRS = ("video", "sticker", "voice", "audio", "gif", "video_note")

BATCH_SYSTEM_PROMPT = (
    "Ты — технический редактор базы по ремонту ноутбуков и видеокарт.\n"
    "На вход подаётся JSON-массив постов с полями id, files, text.\n"
    "Верни ТОЛЬКО валидный JSON-массив объектов для каждого id:\n"
    '[{"id":0,"is_junk_or_request":false,"board":"","rev":"","models":[],"hint":"other","note":""}]\n'
    "Правила:\n"
    "- is_junk_or_request: true только для просьб найти дамп/схему, вопросов, рекламы, промо без файла/замера.\n"
    "- board: базовая маркировка платы без ревизии (6050A2892401, LA-1234P, NM-D011, MS-16GJ, DA0P5HMB6E0).\n"
    "- rev: ревизия платы/прошивки (REV 1.0, A01) или пусто.\n"
    "- models: до 3 моделей ноутбуков/видеокарт.\n"
    "- hint: одно из bios | schematic | boardview | measurements | other.\n"
    "- note: техническая суть до 6 слов без ссылок."
)

DEFAULT_META = {
    "is_junk_or_request": False,
    "board": "",
    "rev": "",
    "models": [],
    "hint": "other",
    "note": "",
}

tg = TelegramClient(
    StringSession(TG_SESSION),
    TG_API_ID,
    TG_API_HASH,
    timeout=45,
    request_retries=5,
    retry_delay=3,
    flood_sleep_threshold=300,
)
TARGET = None
DIALOGS_LOADED = False


class TransientError(Exception):
    """Временный сбой: last_id не двигаем, повторим в следующий запуск."""


def log(*a) -> None:
    print(*a, flush=True)


def discover_gemini_models() -> list[str]:
    """Если GEMINI_MODELS не задан вручную — подтягиваем актуальные текстовые модели от Google + fallback."""
    raw_env = (os.environ.get("GEMINI_MODELS") or os.environ.get("GEMINI_MODEL") or "").strip()
    if raw_env:
        return [m.strip().removeprefix("models/") for m in raw_env.split(",") if m.strip()]

    discovered: list[str] = []
    try:
        r = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": GEMINI_API_KEY},
            timeout=(10, 20),
        )
        if r.status_code == 200:
            skip_words = ("image", "tts", "live", "transcribe", "embedding", "omni", "2.0", "2.5", "pro", "neon", "carbon", "argon")
            allow_words = ("flash-lite", "flash", "hydrogen", "gemma-4")
            for m in r.json().get("models") or []:
                methods = m.get("supportedGenerationMethods") or []
                if "generateContent" not in methods:
                    continue
                name = (m.get("name") or "").removeprefix("models/")
                if not name or any(s in name for s in skip_words):
                    continue
                if any(a in name for a in allow_words):
                    discovered.append(name)
    except Exception as e:
        log(f"Не удалось получить список моделей у Google ({type(e).__name__}), беру встроенный список")

    merged: list[str] = []
    for m in discovered + DEFAULT_GEMINI_MODELS:
        if m not in merged:
            merged.append(m)
    merged.sort(key=lambda x: (0 if "flash-lite" in x else 1 if ("flash" in x or "hydrogen" in x) else 2))
    return merged


GEMINI_MODELS = discover_gemini_models()
_MODEL_CURSOR = 0
_LAST_GEMINI_OK = 0.0


# ------------------------------------------------------------------ платы / ревизии
def key_of(disp: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", disp.upper())[:60]


def valid_key(key: str) -> bool:
    return len(key) >= 4 and bool(re.search(r"\d", key))


def strip_rev_suffix(s: str) -> str:
    # Разделитель обязателен: иначе у DA0P5HMB6E0 отрезался бы "MB6E0" и получалась другая плата.
    return re.sub(r"[-_ ]+(?:REV|VER|MB|PCB)[-_.]?[A-Z0-9.]+$", "", s.upper().strip())


def find_board(text: str) -> tuple[str, str]:
    """Первое ВАЛИДНОЕ вхождение маркировки (с перебором всех совпадений каждого паттерна)."""
    up = (text or "").upper()
    for pat, fmt, digit_group in BOARD_PATTERNS:
        for m in pat.finditer(up):
            if digit_group is not None and not re.search(r"\d", m.group(digit_group)):
                continue
            disp = fmt(m)
            key = key_of(disp)
            if valid_key(key):
                return key, disp
    return "", ""


def canonical_board(raw: str) -> tuple[str, str]:
    """Единая нормализация и для локального пути, и для ответа AI."""
    if not raw:
        return "", ""
    cleaned = strip_rev_suffix(raw)
    key, disp = find_board(cleaned)
    if key:
        return key, disp
    disp = re.sub(r"[^A-Z0-9.]+", "-", cleaned).strip("-.")
    key = key_of(disp)
    return (key, disp) if valid_key(key) else ("", "")


def model_key(model: str) -> str:
    """Ключ по модели без бренда: 'Lenovo G50-70' и 'G50-70' дают одну карточку."""
    up = BRAND_RE.sub(" ", (model or "").upper())
    key = key_of(up)
    return key if valid_key(key) else ""


def norm_rev(val: str) -> str:
    val = re.sub(r"[^A-Za-z0-9.]+", "", val or "").upper()
    val = re.sub(r"^(?:REVISION|REV|VERSION|VER)", "", val)
    return f"REV {val}" if val else ""


def extract_rev(blob: str) -> str:
    for pat in REV_RE:
        m = pat.search(blob or "")
        if m:
            r = norm_rev(m.group(1))
            if r:
                return r
    return ""


# ------------------------------------------------------------------ state
def load_state() -> dict:
    data = {}
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    data.setdefault("last_ids", {})
    data.setdefault("files", {})
    data.setdefault("doc_ids", {})
    data.setdefault("boards", {})
    data.setdefault("unsorted", [])
    data.setdefault("fails", {})
    data.setdefault("orphans", [])
    data.pop("file_sigs", None)  # (имя+размер) больше не используется для дедупа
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


def doc_id_of(m) -> str:
    if m is None:
        return ""
    if getattr(m, "document", None):
        return f"d{m.document.id}"
    if getattr(m, "photo", None):
        return f"p{m.photo.id}"
    return ""


# ------------------------------------------------------------------ Telegram
async def tg_call(fn, *a, timeout_sec: float = 90.0, **kw):
    """Для идемпотентных операций (чтение, скачивание, удаление): таймаут + повтор."""
    for attempt in range(4):
        try:
            return await asyncio.wait_for(fn(*a, **kw), timeout=timeout_sec)
        except FloodWaitError as e:
            if e.seconds > 900:
                raise TransientError(f"FloodWait {e.seconds}s")
            log(f"FloodWait {e.seconds}s, жду")
            await asyncio.sleep(e.seconds + 1)
        except (asyncio.TimeoutError, TimeoutError, ValueError, ConnectionError, OSError) as e:
            if attempt == 3:
                raise TransientError(f"Telegram timeout/error: {type(e).__name__}")
            wait = 4.0 * (attempt + 1)
            log(f"Telegram лагает ({type(e).__name__}), жду {wait:.0f}с (попытка {attempt + 1}/4)")
            await asyncio.sleep(wait)
    raise TransientError("Telegram недоступен после попыток")


async def tg_send(fn, *a, **kw):
    """Для отправки: БЕЗ таймаута и БЕЗ повтора при обрыве (иначе дубли). Повторяем только FloodWait."""
    for _ in range(3):
        try:
            return await fn(*a, **kw)
        except FloodWaitError as e:
            if e.seconds > 900:
                raise TransientError(f"FloodWait {e.seconds}s")
            log(f"FloodWait {e.seconds}s при отправке, жду")
            await asyncio.sleep(e.seconds + 1)
    raise TransientError("FloodWait при отправке")


async def resolve_entity(target):
    global DIALOGS_LOADED
    try:
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)
    except ValueError:
        if DIALOGS_LOADED:
            raise
        async for _ in tg.iter_dialogs():  # весь список: канал по числовому id иначе не найдётся
            pass
        DIALOGS_LOADED = True
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)


# ------------------------------------------------------------------ Gemini
def parse_json_array(raw_text: str) -> list[dict] | None:
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.DOTALL).strip()
    if not txt:
        return None
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", txt, flags=re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    if isinstance(data, dict):
        return [data]
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else None


def _backoff(round_num: int, retry_after: str | None = None) -> None:
    delay = None
    if retry_after:
        try:
            delay = min(60.0, float(retry_after))
        except ValueError:
            delay = None
    if delay is None:
        delay = min(45.0, 5.0 * round_num) + random.random()
    time.sleep(delay)


def gemini_once(payload: list[dict], deadline: float) -> dict[int, dict] | None:
    """Один логический запрос с быстрым перебором моделей при 429/503."""
    global _MODEL_CURSOR, _LAST_GEMINI_OK

    since_ok = time.monotonic() - _LAST_GEMINI_OK
    if _LAST_GEMINI_OK > 0 and since_ok < AI_MIN_INTERVAL:
        time.sleep(AI_MIN_INTERVAL - since_ok)

    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    body = {
        "systemInstruction": {"parts": [{"text": BATCH_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }

    invalid = 0
    attempt = 0
    max_attempts = max(MAX_AI_ATTEMPTS, len(GEMINI_MODELS) * 2)
    while attempt < max_attempts:
        if time.monotonic() > deadline:
            raise TransientError("Вышло время раннера при ожидании Gemini")
        if not GEMINI_MODELS:
            raise RuntimeError("Не осталось рабочих моделей Gemini")

        idx = _MODEL_CURSOR % len(GEMINI_MODELS)
        model = GEMINI_MODELS[idx]
        _MODEL_CURSOR += 1
        attempt += 1

        req_body = body
        if model.startswith("gemma"):
            req_body = {
                "contents": [{
                    "role": "user",
                    "parts": [{"text": f"{BATCH_SYSTEM_PROMPT}\n\nВходные данные:\n{json.dumps(payload, ensure_ascii=False)}"}],
                }],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192},
            }

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, headers=headers, json=req_body, timeout=(10, AI_TIMEOUT))
        except requests.RequestException as e:
            log(f"  Gemini ({model}) #{attempt}: {type(e).__name__}, переключаю модель")
            continue

        sc = r.status_code
        if sc == 200:
            try:
                cands = r.json().get("candidates") or [{}]
                parts = (cands[0].get("content") or {}).get("parts") or []
                raw = "".join(p.get("text", "") for p in parts)
            except Exception:
                raw = ""
            arr = parse_json_array(raw)
            out: dict[int, dict] = {}
            for item in arr or []:
                try:
                    out[int(item["id"])] = item
                except Exception:
                    pass
            if out:
                _MODEL_CURSOR = idx
                _LAST_GEMINI_OK = time.monotonic()
                log(f"  Gemini ({model}): {len(out)}/{len(payload)} постов (попытка #{attempt})")
                return out
            invalid += 1
            log(f"  Gemini ({model}) #{attempt}: невалидный/пустой JSON ({raw[:60]!r})")
            if invalid >= 2:
                return None
            continue

        if sc in (401, 403):
            raise RuntimeError(f"Gemini HTTP {sc}: проверьте ключ/доступ: {r.text[:200]}")

        if sc in (400, 404):
            log(f"  Gemini модель {model}: HTTP {sc}, убираю из списка: {r.text[:150]}")
            if model in GEMINI_MODELS:
                GEMINI_MODELS.remove(model)
            continue

        if len(GEMINI_MODELS) > 1 and (attempt % len(GEMINI_MODELS) != 0):
            log(f"  Gemini ({model}) #{attempt}: HTTP {sc}, сразу переключаю на следующую модель")
            continue

        round_num = max(1, attempt // max(1, len(GEMINI_MODELS)))
        log(f"  Gemini ({model}) #{attempt}: HTTP {sc} (все модели заняты, круг #{round_num}), жду")
        _backoff(round_num, r.headers.get("Retry-After") if sc == 429 else None)

    raise TransientError("Gemini недоступен после всех попыток")


def classify_batch(payload: list[dict], deadline: float) -> dict[int, dict]:
    """При невалидном ответе или пропавших id делит батч, а не крутит тот же запрос до дедлайна."""
    if not payload:
        return {}
    res = gemini_once(payload, deadline)
    if not res:
        if len(payload) == 1:
            log(f"  пост id={payload[0]['id']} не разобран AI, пойдёт по регуляркам")
            return {}
        mid = len(payload) // 2
        out = classify_batch(payload[:mid], deadline)
        out.update(classify_batch(payload[mid:], deadline))
        return out
    missing = [p for p in payload if p["id"] not in res]
    if missing:
        res.update(classify_batch(missing, deadline))
    return res


# ------------------------------------------------------------------ подготовка файлов
def is_candidate(m) -> bool:
    if not (m.document or m.photo):
        return False
    return not any(getattr(m, a, None) for a in SKIP_ATTRS)


async def _read_chunk(m, offset: int) -> bytes:
    async def go() -> bytes:
        buf = b""
        async for c in tg.iter_download(m.document, offset=offset, limit=1, request_size=PART_BYTES):
            buf += c
        return buf

    return await tg_call(go, timeout_sec=60.0)


async def partial_digest(m, size: int, doc_key: str | None) -> str:
    """Для файлов больше FULL_HASH_MB: размер + первый и последний мегабайт."""
    try:
        h = hashlib.sha256(str(size).encode())
        h.update(await _read_chunk(m, 0))
        last_off = ((size - 1) // PART_BYTES) * PART_BYTES
        if last_off:
            h.update(await _read_chunk(m, last_off))
        return "part-" + h.hexdigest()
    except Exception as e:
        log(f"  partial-hash не удался ({type(e).__name__}), беру id документа")
        return f"tgdoc-{doc_key}-{size}"


async def prepare_item(m, state: dict, run_hashes: set):
    """None = дубликат/пропуск. TransientError = повторить в следующий запуск."""
    is_photo = bool(m.photo and not m.document)
    doc_key = str(m.document.id) if m.document else None
    if doc_key and doc_key in state["doc_ids"]:
        return None  # тот же документ, бесплатная проверка без скачивания

    raw_name = m.file.name if (m.file and m.file.name) else ""
    name = safe_name(raw_name, f"photo_{m.id}.jpg" if is_photo else f"file_{m.id}")
    size = m.file.size if (m.file and m.file.size) else 0
    data, inner = None, []

    if is_photo:
        data = await tg_call(tg.download_media, m, file=bytes, timeout_sec=45.0)
        if not data:
            return None
        digest = sha256_bytes(data)
    elif 0 < size <= FULL_HASH_MB * MB:
        blob = await tg_call(tg.download_media, m, file=bytes, timeout_sec=60.0 + size / (512 * 1024))
        if not blob:
            return None
        digest = sha256_bytes(blob)
        if name.lower().endswith(".zip"):
            inner = zip_names(blob)
    else:
        digest = await partial_digest(m, size, doc_key)

    if digest in state["files"] or digest in run_hashes:
        if doc_key:
            state["doc_ids"][doc_key] = digest
        return None

    return {
        "name": name,
        "size": size,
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


def apply_unit_meta(state: dict, ch_key: str, items: list[dict], caption: str, meta: dict, pending: dict) -> bool:
    if meta.get("is_junk_or_request"):
        for it in items:
            if it["doc_key"]:
                state["doc_ids"][it["doc_key"]] = "junk"
        return False

    models = meta.get("models") or []
    if isinstance(models, str):
        models = [models]
    models = [str(x).strip() for x in models if str(x).strip()][:4]

    unit_key, unit_disp = canonical_board(str(meta.get("board") or ""))
    if not unit_key:
        unit_key, unit_disp = find_board(caption)
    if not unit_key:
        for mo in models:
            k = model_key(mo)
            if k:
                unit_key, unit_disp = k, mo
                break

    unit_rev = norm_rev(str(meta.get("rev") or "")) or extract_rev(caption)
    hint = str(meta.get("hint") or "other")
    note = str(meta.get("note") or "").strip()

    placed = False
    existing_unsorted = {(u.get("channel"), u.get("msg_id")) for u in state["unsorted"]}
    for it in items:
        key, disp = find_board(" ".join([it["name"]] + it["inner"]))
        if not key:
            key, disp = unit_key, unit_disp
        if not key:
            pair = (ch_key, it["src"].id)
            if pair not in existing_unsorted:
                state["unsorted"].append({"channel": ch_key, "msg_id": it["src"].id, "name": it["name"]})
                existing_unsorted.add(pair)
            if it["doc_key"]:
                state["doc_ids"][it["doc_key"]] = "unsorted"
            continue

        p = pending.setdefault(key, {"board": disp, "models": [], "notes": [], "items": []})
        if disp and len(disp) > len(p["board"]):
            p["board"] = disp
        for mo in models:
            if mo.lower() not in [x.lower() for x in p["models"]]:
                p["models"].append(mo)
        if note and note not in p["notes"]:
            p["notes"].append(note)

        it["kind"] = kind_for(it["name"], hint, it["inner"])
        it["rev"] = extract_rev(it["name"]) or unit_rev
        p["items"].append(it)
        placed = True

    if len(state["unsorted"]) > MAX_UNSORTED:
        state["unsorted"] = state["unsorted"][-MAX_UNSORTED:]
    return placed


# ------------------------------------------------------------------ публикация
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
        if len(base) + sum(len(x) + 1 for x in lines) + len(line) + 30 > CAPTION_LIMIT:
            lines.append(f"…и ещё {len(files) - i}")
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


async def refresh_chunk_refs(chunk: list[dict]) -> None:
    """Обновляет протухший file_reference через get_messages без скачивания файлов."""
    by_peer: dict[int, list[dict]] = {}
    for s in chunk:
        if s["data"] is not None or not s.get("src"):
            continue
        peer_id = getattr(s["src"], "chat_id", None)
        if peer_id:
            by_peer.setdefault(peer_id, []).append(s)

    for peer_id, items in by_peer.items():
        ids = [s["src"].id for s in items]
        try:
            fresh_msgs = await tg_call(tg.get_messages, peer_id, ids=ids, timeout_sec=30.0)
            fresh_map = {m.id: m for m in fresh_msgs if m}
            for s in items:
                if s["src"].id in fresh_map:
                    s["src"] = fresh_map[s["src"].id]
        except Exception as e:
            log(f"Не удалось обновить file_reference: {e}")


async def send_chunk(chunk: list[dict], first_caption: str) -> list:
    async def attempt(use_media: bool) -> list:
        files = [await source_file(s, use_media) for s in chunk]
        if len(files) == 1:
            r = await tg_send(tg.send_file, TARGET, files[0], caption=first_caption or None, force_document=True)
            return [r]
        caps = [first_caption] + [""] * (len(files) - 1) if first_caption else None
        r = await tg_send(tg.send_file, TARGET, files, caption=caps, force_document=True)
        return list(r)

    try:
        return await attempt(True)
    except TransientError:
        raise
    except Exception as e:
        if "FILE_REFERENCE" in str(e).upper():
            log(f"Протух file_reference ({e}), обновляю ссылки без скачивания...")
            await refresh_chunk_refs(chunk)
            try:
                return await attempt(True)
            except TransientError:
                raise
            except Exception as e2:
                log(f"Повтор по свежей ссылке не удался ({e2}), пробую через байты")
                return await attempt(False)
        log(f"Отправка по ссылке не удалась ({e}), пробую через байты")
        return await attempt(False)


async def publish_board(state: dict, key: str, pend: dict, force: bool = False) -> None:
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

    old_ids = list(dict.fromkeys(entry["post_ids"]))
    old_by_id = {}
    if old_ids:
        got = await tg_call(tg.get_messages, TARGET, ids=old_ids)
        old_by_id = {m.id: m for m in got if m}

    seen_docs: set[str] = set()
    seen_shas: set[str] = set()
    send_list: list[dict] = []
    removed = 0

    for f in entry["files"]:
        om = old_by_id.get(f.get("msg_id"))
        if not (om and om.media):
            log(f"  [{key}] сообщение {f.get('msg_id')} пропало, файл {f['name']} убран из карточки")
            removed += 1
            continue
        did = doc_id_of(om)
        if (did and did in seen_docs) or (f.get("sha") and f["sha"] in seen_shas):
            removed += 1
            continue
        send_list.append({"meta": f, "src": om, "data": None})
        if did:
            seen_docs.add(did)
        if f.get("sha"):
            seen_shas.add(f["sha"])

    added = 0
    for it in pend["items"]:
        if it["sha"] in seen_shas or (it["doc_key"] and f"d{it['doc_key']}" in seen_docs):
            continue
        meta = {"name": it["name"], "size": it["size"], "kind": it["kind"], "rev": it["rev"], "sha": it["sha"], "msg_id": None}
        send_list.append({"meta": meta, "src": it["src"], "data": it["data"]})
        seen_shas.add(it["sha"])
        if it["doc_key"]:
            seen_docs.add(f"d{it['doc_key']}")
        added += 1

    if not added and not removed and not force:
        return

    if not send_list:
        if old_ids:
            await tg_call(tg.delete_messages, TARGET, old_ids)
        entry["files"], entry["post_ids"] = [], []
        state["boards"][key] = entry
        return

    send_list.sort(key=lambda s: (
        KIND_ORDER.get(s["meta"]["kind"], 99), s["meta"].get("rev") or "", s["meta"]["name"].lower()
    ))
    files_meta = [s["meta"] for s in send_list]
    caption = build_caption(key, entry, files_meta)

    new_ids: list[int] = []
    try:
        for ci in range(0, len(send_list), ALBUM_SIZE):
            chunk = send_list[ci:ci + ALBUM_SIZE]
            msgs = await send_chunk(chunk, caption if ci == 0 else "")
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
        if it["doc_key"]:
            state["doc_ids"][it["doc_key"]] = it["sha"]
    log(f"  [{key}] опубликовано файлов: {len(files_meta)} (новых {added}, убрано {removed})")


# ------------------------------------------------------------------ cleanup (ручной)
async def cleanup_target(state: dict, mode: str, deadline: float) -> None:
    """Работает по state, а не по разбору канала. Удаляет только точные дубли (тот же document.id)."""
    if mode not in ("dry", "apply"):
        return
    log(f"== Cleanup ({mode})")
    referenced: set[int] = set()
    touched = 0
    for key, entry in list(state["boards"].items()):
        if time.monotonic() > deadline:
            break
        ids = entry.get("post_ids") or []
        referenced.update(ids)
        if not ids:
            continue
        got = await tg_call(tg.get_messages, TARGET, ids=ids)
        by_id = {m.id: m for m in got if m}
        seen, dups, missing = set(), 0, 0
        for f in entry["files"]:
            om = by_id.get(f.get("msg_id"))
            if not (om and om.media):
                missing += 1
                continue
            did = doc_id_of(om)
            if did and did in seen:
                dups += 1
            elif did:
                seen.add(did)
        if not (dups or missing):
            continue
        touched += 1
        log(f"  [{key}] дублей: {dups}, пропавших: {missing}")
        if mode == "apply":
            try:
                await publish_board(state, key, {"board": "", "models": [], "notes": [], "items": []}, force=True)
                await asyncio.sleep(0.8)
            except Exception as e:
                log(f"  [{key}] ошибка пересборки: {e}")

    orphans = []
    async for m in tg.iter_messages(TARGET, limit=ORPHAN_SCAN):
        if (m.document or m.photo) and m.id not in referenced:
            orphans.append(m.id)
    state["orphans"] = orphans[:1000]
    log(f"== Cleanup: затронуто карточек {touched}; сообщений с файлами вне state: {len(orphans)} (см. state['orphans'])")
    save_state(state)


# ------------------------------------------------------------------ каналы
async def process_channel(state: dict, ch_url: str, deadline: float) -> bool:
    """True, если в канале остались необработанные сообщения и прогресс в этом запуске был."""
    entity = await resolve_entity(ch_url)
    ch_key = getattr(entity, "username", None) or ch_url
    min_id = int(state["last_ids"].get(ch_key, 0))
    log(f"== {ch_key}, с id {min_id}")

    msgs = [m async for m in tg.iter_messages(
        entity, min_id=min_id, reverse=True, limit=MAX_MESSAGES_PER_RUN
    )]
    units = build_units(msgs)
    if len(msgs) >= MAX_MESSAGES_PER_RUN and len(units) > 1:
        units = units[:-1]  # последний альбом мог обрезаться лимитом
    log(f"  сообщений: {len(msgs)}, единиц: {len(units)}")

    pending: dict = {}
    run_hashes: set = set()
    committed_id = min_id
    latest_seen_id = min_id
    ai_queue: list[dict] = []
    stop_channel = False
    time_up = False

    async def flush_ai_and_publish(ai_deadline: float) -> None:
        nonlocal committed_id
        if ai_queue:
            batch_req = [
                {"id": q["uid"], "files": (q["names"] + q["inner"])[:20], "text": q["caption"][:600]}
                for q in ai_queue
            ]
            ai_results = await asyncio.to_thread(classify_batch, batch_req, ai_deadline)
            for q in ai_queue:
                meta = ai_results.get(q["uid"]) or DEFAULT_META
                apply_unit_meta(state, ch_key, q["items"], q["caption"], meta, pending)
            ai_queue.clear()

        for key in list(pending.keys()):
            await publish_board(state, key, pending[key])
            del pending[key]
            await asyncio.sleep(0.5)

        committed_id = latest_seen_id
        state["last_ids"][ch_key] = committed_id
        save_state(state)

    for idx, unit in enumerate(units, start=1):
        if idx % 10 == 0:
            log(f"  [{ch_key}] {idx}/{len(units)} (в AI-батче: {len(ai_queue)})")
        if time.monotonic() > deadline:
            log("  лимит времени, останавливаюсь")
            stop_channel = True
            time_up = True
            break

        cands = [m for m in unit if is_candidate(m)]
        unit_max = max(m.id for m in unit)
        items = []
        for m in cands:
            try:
                it = await prepare_item(m, state, run_hashes)
            except TransientError as e:
                fk = f"{ch_key}:{m.id}"
                state["fails"][fk] = state["fails"].get(fk, 0) + 1
                if state["fails"][fk] >= 3:
                    log(f"  msg {m.id} падает {state['fails'][fk]} раза подряд, пропускаю: {e}")
                    continue
                log(f"  временный сбой Telegram (msg {m.id}): {e}")
                stop_channel = True
                break
            if it:
                items.append(it)
                run_hashes.add(it["sha"])

        if stop_channel:
            break

        latest_seen_id = unit_max
        if not items:
            if not pending and not ai_queue:
                committed_id = latest_seen_id
                state["last_ids"][ch_key] = committed_id
            continue

        ai_queue.append({
            "uid": idx,
            "items": items,
            "caption": "\n".join(m.message for m in unit if m.message).strip(),
            "names": [i["name"] for i in items],
            "inner": [n for i in items for n in i["inner"]],
        })

        if len(ai_queue) >= AI_BATCH_SIZE:
            try:
                await flush_ai_and_publish(deadline)
            except Exception as e:
                log(f"  сбой обработки/публикации: {e}")
                stop_channel = True
                break

    if ai_queue or pending:
        try:
            await flush_ai_and_publish(deadline + 180)
        except Exception as e:
            log(f"  сбой финальной публикации: {e}")
        save_state(state)

    progressed = committed_id > min_id
    return progressed and (len(msgs) >= MAX_MESSAGES_PER_RUN or time_up)


async def main() -> None:
    global TARGET
    has_more = False
    state = load_state()
    log(f"Модели Gemini: {GEMINI_MODELS}; batch={AI_BATCH_SIZE}; cleanup: {CLEANUP_MODE}")
    deadline = time.monotonic() + MAX_RUNTIME_MIN * 60

    await tg.connect()
    try:
        if not await tg.is_user_authorized():
            sys.exit("TG_SESSION невалидна: сгенерируйте её заново")
        TARGET = await resolve_entity(TARGET_CHANNEL_ID)
        await cleanup_target(state, CLEANUP_MODE, deadline)

        for ch in CHANNELS:
            if time.monotonic() > deadline:
                has_more = True
                break
            try:
                has_more |= bool(await process_channel(state, ch, deadline))
            except Exception:
                log(f"Ошибка в канале {ch}:\n{traceback.format_exc()}")
    finally:
        save_state(state)
        await tg.disconnect()

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"has_more={'true' if has_more else 'false'}\n")
    log(f"has_more={has_more}")


if __name__ == "__main__":
    asyncio.run(main())
