import asyncio
import datetime
import io
import json
import os
import sys
import time
import traceback
from pathlib import Path

print(f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] raw_copy старт", flush=True)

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

TARGET_CHANNEL_ID = require_int_env("TARGET_CHANNEL_ID", -1005684382147)
STATE_FILE = Path(require_str_env("STATE_FILE", "archive_state_v2.json"))
MAX_MESSAGES_PER_RUN = require_int_env("MAX_MESSAGES_PER_RUN", 1000)
MAX_RUNTIME_MIN = require_float_env("MAX_RUNTIME_MIN", 24.0)
SEND_DELAY = require_float_env("SEND_DELAY", 3.5)  # повышенная пауза для большого канала biosarchive
MAX_WAIT_FLOOD_SEC = require_int_env("MAX_WAIT_FLOOD_SEC", 7200)  # ждём FloodWait до 2 часов внутри рана
SAVE_EVERY = 25

# Очередь каналов: держи активным ТОЛЬКО ОДИН канал за раз.
CHANNELS = [
    # "https://t.me/BIOSARCHIVE_PHOTOS",  # <-- готово
    # "https://t.me/videocard_notebook_resistance",  # <-- готово
    # "https://t.me/schematicslaptop",  # <-- готово
    "https://t.me/biosarchive",  # <-- последний, самый большой
]

tg = TelegramClient(
    StringSession(TG_SESSION),
    TG_API_ID,
    TG_API_HASH,
    timeout=30,
    request_retries=2,
    retry_delay=1,
    flood_sleep_threshold=0,  # сами контролируем сон и проверяем дедлайн раннера
)

TARGET = None
DIALOGS_LOADED = False
RUN_DEADLINE = 0.0


class LongFloodWait(Exception):
    """FloodWait слишком долгий или не влезает в остаток времени раннера."""


class TransientError(Exception):
    """Временный сбой при работе с конкретным запросом/файлом."""


def log(*a) -> None:
    print(*a, flush=True)


# ------------------------------------------------------------------ state
def load_state() -> dict:
    data = {}
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"Не удалось прочитать {STATE_FILE} ({e}), начинаю с чистого state")
    data.setdefault("last_ids", {})
    data.setdefault("fails", {})
    return data


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ------------------------------------------------------------------ Telegram
async def wait_flood(seconds: int, context: str = "") -> None:
    """Пережидает FloodWait с запасом +30с, если он в пределах лимита и влезает в время раннера."""
    wait_sec = seconds + 30
    remaining = RUN_DEADLINE - time.monotonic() - 120  # 2 мин запас на сохранение стейта
    if seconds > MAX_WAIT_FLOOD_SEC or wait_sec > remaining:
        raise LongFloodWait(
            f"FloodWait {seconds}s (~{seconds // 60} мин) {context} не влезает в окно раннера"
        )
    resume_at = (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=wait_sec)
    ).strftime("%H:%M:%S UTC")
    log(f" FloodWait {seconds}s {context}: жду {wait_sec}s (до ~{resume_at}) и продолжаю...")
    await asyncio.sleep(wait_sec)


async def tg_call(fn, *a, timeout_sec: float = 45.0, **kw):
    for attempt in range(3):
        try:
            return await asyncio.wait_for(fn(*a, **kw), timeout=timeout_sec)
        except FloodWaitError as e:
            await wait_flood(e.seconds, "при чтении")
        except (asyncio.TimeoutError, TimeoutError, ValueError, ConnectionError, OSError) as e:
            if attempt == 2:
                raise TransientError(f"Telegram timeout/error: {type(e).__name__}")
            await asyncio.sleep(2.0)
    raise TransientError("Telegram недоступен после попыток")


async def tg_send(fn, *a, **kw):
    for _ in range(4):
        try:
            return await fn(*a, **kw)
        except FloodWaitError as e:
            await wait_flood(e.seconds, "при отправке")
            # После длинного флуда даём дополнительную паузу перед повторной попыткой
            await asyncio.sleep(max(5.0, SEND_DELAY * 2))
    raise TransientError("FloodWait при отправке после нескольких попыток")


async def resolve_entity(target):
    global DIALOGS_LOADED
    try:
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)
    except ValueError:
        if DIALOGS_LOADED:
            raise
        async for _ in tg.iter_dialogs():
            pass
        DIALOGS_LOADED = True
        return await tg_call(tg.get_entity, target, timeout_sec=30.0)


# ------------------------------------------------------------------ группировка и копирование
def build_units(msgs: list) -> list[list]:
    """Склеивает сообщения одного альбома (grouped_id) в единый блок."""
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


def is_real_media(m) -> bool:
    """Отбирает только фото и документы (файлы, видео, архивы), отсекая превью ссылок (MessageMediaWebPage)."""
    return bool(getattr(m, "photo", None) or getattr(m, "document", None))


async def download_fallback_files(unit: list) -> list[io.BytesIO]:
    """Запасной вариант: скачиваем вложения в память, если прямая серверная копия не сработала."""
    files = []
    for m in unit:
        if not is_real_media(m):
            continue
        data = await tg_call(
            tg.download_media,
            m,
            file=bytes,
            timeout_sec=120.0,
        )
        if not data:
            continue
        bio = io.BytesIO(data)
        raw_name = m.file.name if (m.file and m.file.name) else ""
        if not raw_name:
            ext = ".jpg" if m.photo else ""
            raw_name = f"file_{m.id}{ext}"
        bio.name = raw_name
        files.append(bio)
    return files


async def copy_unit(unit: list) -> bool:
    """Копирует одиночный пост или альбом 1-в-1 в TARGET. False = сервисное пустое сообщение."""
    if all(getattr(m, "action", None) is not None for m in unit):
        return False

    media_msgs = [m for m in unit if is_real_media(m)]
    texts = [m.text for m in unit if m.text]
    caption = "\n".join(texts).strip() if texts else ""

    if not media_msgs:
        if not caption:
            return False
        await tg_send(tg.send_message, TARGET, caption)
        return True

    if len(media_msgs) == 1:
        m = media_msgs[0]
        try:
            await tg_send(tg.send_file, TARGET, m.media, caption=caption or None)
            return True
        except (LongFloodWait, TransientError):
            raise
        except Exception as e:
            log(f" Прямое копирование msg {m.id} не удалось ({e}), качаю байтами...")
            files = await download_fallback_files([m])
            if not files:
                raise TransientError(f"Не удалось скачать медиа msg {m.id}")
            await tg_send(tg.send_file, TARGET, files[0], caption=caption or None)
            return True

    media_list = [m.media for m in media_msgs]
    captions = [caption] + [""] * (len(media_list) - 1) if caption else None
    try:
        await tg_send(tg.send_file, TARGET, media_list, caption=captions)
        return True
    except (LongFloodWait, TransientError):
        raise
    except Exception as e:
        log(f" Прямое копирование альбома (msg {media_msgs[0].id}) не удалось ({e}), качаю байтами...")
        files = await download_fallback_files(media_msgs)
        if not files:
            raise TransientError(f"Не удалось скачать альбом msg {media_msgs[0].id}")
        caps = [caption] + [""] * (len(files) - 1) if caption else None
        await tg_send(tg.send_file, TARGET, files, caption=caps)
        return True


# ------------------------------------------------------------------ обработка канала
async def process_channel(state: dict, ch_url: str, deadline: float) -> bool:
    """Возвращает True, если в канале ещё остались посты и нужно продолжить в следующем запуске."""
    entity = await resolve_entity(ch_url)
    ch_key = getattr(entity, "username", None) or ch_url
    min_id = int(state["last_ids"].get(ch_key, 0))
    log(f"== Канал: {ch_key} | старт с msg_id > {min_id}")

    msgs = [
        m async for m in tg.iter_messages(
            entity,
            min_id=min_id,
            reverse=True,
            limit=MAX_MESSAGES_PER_RUN,
        )
    ]

    if not msgs:
        log(f"== {ch_key}: новых постов нет, канал полностью выкачан!")
        return False

    units = build_units(msgs)
    if len(msgs) >= MAX_MESSAGES_PER_RUN and len(units) > 1:
        units = units[:-1]

    log(f" Получено сообщений: {len(msgs)}, постов/альбомов к копированию: {len(units)}")

    copied = 0
    committed_id = min_id
    time_up = False
    flood_paused = False

    for idx, unit in enumerate(units, start=1):
        if time.monotonic() > deadline:
            log(" Лимит времени раннера, сохраняюсь и выхожу...")
            time_up = True
            break

        unit_max_id = max(m.id for m in unit)
        try:
            ok = await copy_unit(unit)
            committed_id = unit_max_id
            state["last_ids"][ch_key] = committed_id

            if ok:
                copied += 1
                if copied % 10 == 0:
                    log(f" [{ch_key}] скопировано {copied} постов (текущий msg_id={committed_id})")
                if copied % SAVE_EVERY == 0:
                    save_state(state)
                if copied % 100 == 0:
                    log(" Пауза 15 сек после 100 постов для охлаждения лимитов...")
                    await asyncio.sleep(15.0)
                else:
                    await asyncio.sleep(SEND_DELAY)

        except LongFloodWait as e:
            log(f" {e} на msg_id={unit_max_id}. Останавливаю цепочку до следующего запуска по cron.")
            save_state(state)
            flood_paused = True
            break

        except Exception as e:
            fk = f"{ch_key}:{unit_max_id}"
            fails = state["fails"].get(fk, 0) + 1
            state["fails"][fk] = fails
            log(f" Ошибка на msg_id={unit_max_id} (попытка {fails}): {e}")
            save_state(state)
            if fails >= 3:
                log(f" Пропускаю проблемный msg_id={unit_max_id} после 3 неудачных попыток")
                committed_id = unit_max_id
                state["last_ids"][ch_key] = committed_id
                save_state(state)
            else:
                time_up = True
                break

    save_state(state)
    log(f"== Итог по {ch_key}: скопировано {copied} постов, последний msg_id={committed_id}")

    if flood_paused:
        return False

    progressed = committed_id > min_id
    return progressed and (len(msgs) >= MAX_MESSAGES_PER_RUN or time_up)


async def main() -> None:
    global TARGET, RUN_DEADLINE
    if not CHANNELS:
        sys.exit("Список CHANNELS пуст — раскомментируй один канал для выкачки.")

    has_more = False
    state = load_state()
    RUN_DEADLINE = time.monotonic() + MAX_RUNTIME_MIN * 60

    await tg.connect()
    try:
        if not await tg.is_user_authorized():
            sys.exit("TG_SESSION невалидна: сгенерируйте её заново")

        TARGET = await resolve_entity(TARGET_CHANNEL_ID)

        for ch in CHANNELS:
            if time.monotonic() > RUN_DEADLINE:
                has_more = True
                break
            try:
                has_more |= bool(await process_channel(state, ch, RUN_DEADLINE))
            except Exception:
                log(f"Критическая ошибка в канале {ch}:\n{traceback.format_exc()}")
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
