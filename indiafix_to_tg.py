import asyncio
import json
import os
import re
import shutil
import time

import gdown
import requests
from bs4 import BeautifulSoup
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

# Ключи из GitHub Secrets (переменные окружения)
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION_STRING = os.environ.get("TG_SESSION_STRING", "").strip()
RAW_CHANNEL = os.environ.get("TG_CHANNEL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

if not SESSION_STRING:
    raise RuntimeError("TG_SESSION_STRING пуст! Проверь секрет TG_SESSION в GitHub Actions.")
if not RAW_CHANNEL:
    raise RuntimeError("TG_CHANNEL пуст! Проверь секрет TARGET_CHANNEL_ID в GitHub Actions.")

CHANNEL = int(RAW_CHANNEL) if RAW_CHANNEL.lstrip("-").isdigit() else RAW_CHANNEL

# Порядок перебора моделей Gemini (от самой быстрой/дешёвой к запасным)
GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
]

STATE_FILE = "indiafix_uploaded.json"
FEED_URL = "https://www.indiafix.in/feeds/posts/default"
MAX_ITEMS_PER_RUN = int(os.environ.get("MAX_ITEMS_PER_RUN", "10000"))
MAX_RUNTIME_SECONDS = int(os.environ.get("MAX_RUNTIME_MINUTES", "300")) * 60

GDRIVE_FILE_RE = re.compile(
    r"https?://drive\.google\.com/(?:file/d/|open\?id=|uc\?id=)([a-zA-Z0-9_-]{20,})"
)
GDRIVE_FOLDER_RE = re.compile(
    r"https?://drive\.google\.com/drive/(?:u/\d+/)?folders/([a-zA-Z0-9_-]{20,})"
)

BOARD_PATTERNS = [
    r"\bLA-[A-Z0-9]{3,6}P?\b",
    r"\bLS-[A-Z0-9]{3,6}P?\b",
    r"\bDA0[A-Z0-9]{5,10}\b",
    r"\bNM-[A-Z0-9]{3,6}\b",
    r"\b820-[0-9]{4,5}(?:-[A-Z0-9]+)?\b",
    r"\bMBX-[0-9]{3,4}\b",
    r"\b[A-Z]{2,3}\d{3,4}[A-Z]{1,3}\b",
    r"\b[A-Z]{1,2}\d{2,4}(?:MB|MAIN)\b",
    r"\b\d{5}-\d[A-Z0-9]?\b",
    r"\bGH[457][A-Z0-9]{2}\b",
    r"\bEA[0-9]{2,3}_[A-Z0-9]+\b",
    r"\bNB\d{4}_MB\b",
]
BOARD_RE = re.compile("|".join(f"(?:{p})" for p in BOARD_PATTERNS), re.IGNORECASE)
REV_RE = re.compile(r"\b(?:rev|ver|revision|r)[\s.:_-]*([0-9]+(?:\.[0-9]+)?[a-z]?)\b", re.IGNORECASE)

EXT_TO_TYPE = {
    ".pdf": "Schematic",
    ".brd": "Boardview",
    ".fz": "Boardview",
    ".cad": "Boardview",
    ".bv": "Boardview",
    ".bdv": "Boardview",
    ".tvw": "Boardview",
    ".bin": "BIOS / Dump",
    ".rom": "BIOS / Dump",
    ".fd": "BIOS",
    ".cap": "BIOS",
    ".zip": "Archive",
    ".rar": "Archive",
    ".7z": "Archive",
}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_state(done_set):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(done_set)), f, ensure_ascii=False, indent=2)


def clean_tag(text):
    return re.sub(r"[^a-zA-Z0-9_]", "", str(text))


def build_caption_regex(title, file_path, labels=None):
    labels = labels or []
    fname = os.path.basename(file_path)
    search_text = f"{title} {fname}"

    boards = []
    for m in BOARD_RE.finditer(search_text):
        code = m.group(0).upper()
        if code not in boards:
            boards.append(code)

    rev_match = REV_RE.search(search_text)
    rev = rev_match.group(1).upper() if rev_match else ""

    file_types = []
    ext = os.path.splitext(fname)[1].lower()
    if ext in EXT_TO_TYPE:
        file_types.append(EXT_TO_TYPE[ext])

    low_text = f"{title} {' '.join(labels)} {fname}".lower()
    if ("schematic" in low_text or "схем" in low_text) and "Schematic" not in file_types:
        file_types.append("Schematic")
    if "boardview" in low_text and "Boardview" not in file_types:
        file_types.append("Boardview")
    if "bios" in low_text and "BIOS" not in file_types and "BIOS / Dump" not in file_types:
        file_types.append("BIOS")

    lines = [title.strip(), ""]
    if boards:
        lines.append(f"Плата: {', '.join(boards)}")
    if rev:
        lines.append(f"Ревизия: {rev}")
    if file_types:
        lines.append(f"Тип: {' / '.join(file_types)}")
    lines.append(f"Файл: {fname}")

    tags = [f"#{clean_tag(b)}" for b in boards]
    for l in labels:
        t = clean_tag(l)
        if t and len(t) <= 25:
            tags.append(f"#{t}")
    for ft in file_types:
        t = clean_tag(ft.replace(" / ", "_").lower())
        if t:
            tags.append(f"#{t}")

    unique_tags = list(dict.fromkeys(tags))
    if unique_tags:
        lines.append("")
        lines.append(" ".join(unique_tags[:8]))

    return "\n".join(lines)[:1024]


def format_caption_with_gemini(title, file_path, post_text_snippet="", labels=None):
    if not GEMINI_API_KEY:
        return build_caption_regex(title, file_path, labels)

    fname = os.path.basename(file_path)
    prompt = f"""Ты разбираешь карточку файла для ремонта ноутбуков/ПК.
Извлеки данные из заголовка, имени файла и фрагмента текста.
Верни СТРОГО валидный JSON без markdown и пояснений со следующими полями:
- "brand": бренд устройства (Acer, Asus, HP, Lenovo, Dell, Apple и т.д.), или ""
- "model": модель устройства (например, Aspire AL16-51P), или ""
- "board": маркировка материнской платы/платформы (например, TU141AL, LA-K091P, DA0R33MB6F0, NM-C821, 820-00165), или ""
- "rev": ревизия платы (например, 3.0, 2.1A, 1.0), или ""
- "type": массив типов из ["Schematic", "Boardview", "BIOS", "EC", "Dump", "Archive"]
- "hashtags": массив из 3-6 коротких латинских тегов без # (маркировка, бренд, тип)

Заголовок: {title}
Имя файла: {fname}
Текст: {post_text_snippet[:500]}
"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }

    for model in GEMINI_MODELS:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={GEMINI_API_KEY}"
        )
        try:
            r = requests.post(url, json=payload, timeout=15)
            if r.status_code != 200:
                print(f"[Gemini {model}] HTTP {r.status_code}, пробуем следующую...")
                continue

            raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            data = json.loads(raw)

            header_parts = [p for p in (data.get("brand"), data.get("model"), data.get("board")) if p]
            header = " ".join(header_parts) if header_parts else title.strip()
            if data.get("rev"):
                header += f" Rev {data['rev']}"

            lines = [header, ""]
            if data.get("board"):
                lines.append(f"Плата: {data['board']}")
            if data.get("rev"):
                lines.append(f"Ревизия: {data['rev']}")
            if data.get("type"):
                lines.append(f"Тип: {' / '.join(data['type'])}")
            lines.append(f"Файл: {fname}")

            tags = [f"#{clean_tag(t)}" for t in data.get("hashtags", []) if clean_tag(t)]
            tags = list(dict.fromkeys(tags))
            if tags:
                lines.append("")
                lines.append(" ".join(tags[:8]))

            return "\n".join(lines)[:1024]
        except Exception as e:
            print(f"[Gemini {model}] ошибка: {e}")

    print("Все модели Gemini недоступны, используем fallback на регулярки.")
    return build_caption_regex(title, file_path, labels)


def fetch_all_posts():
    posts = []
    start_index = 1
    page_size = 150

    while True:
        params = {
            "alt": "json",
            "max-results": page_size,
            "start-index": start_index,
        }
        r = requests.get(FEED_URL, params=params, timeout=30)
        r.raise_for_status()
        feed = r.json().get("feed", {})
        total = int(feed.get("openSearch$totalResults", {}).get("$t", 0))
        entries = feed.get("entry", [])

        if not entries:
            break

        for entry in entries:
            title = entry.get("title", {}).get("$t", "").strip()
            html = entry.get("content", {}).get("$t", "")
            labels = [cat.get("term", "") for cat in entry.get("category", [])]
            posts.append((title, html, labels))

        print(f"Собрано постов: {len(posts)} из {total}")
        start_index += len(entries)
        if total and len(posts) >= total:
            break

    return posts


def extract_gdrive_links(html):
    soup = BeautifulSoup(html, "html.parser")
    text_snippet = soup.get_text(" ", strip=True)[:600]
    found = []
    seen = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        m_file = GDRIVE_FILE_RE.search(href)
        if m_file:
            gid = m_file.group(1)
            if ("file", gid) not in seen:
                seen.add(("file", gid))
                found.append(("file", gid))
            continue

        m_folder = GDRIVE_FOLDER_RE.search(href)
        if m_folder:
            gid = m_folder.group(1)
            if ("folder", gid) not in seen:
                seen.add(("folder", gid))
                found.append(("folder", gid))

    return found, text_snippet


async def send_to_tg(client, file_path, caption):
    while True:
        try:
            await client.send_file(
                CHANNEL,
                file_path,
                caption=caption[:1024],
                force_document=True,
            )
            break
        except FloodWaitError as e:
            print(f"FloodWait: ждём {e.seconds} сек...")
            await asyncio.sleep(e.seconds + 3)


async def main():
    start_time = time.time()
    done = load_state()
    posts = fetch_all_posts()
    print(f"Всего постов в ленте: {len(posts)} | Уже загружено: {len(done)} | Канал: {CHANNEL}")

    session = StringSession(SESSION_STRING)
    processed = 0

    async with TelegramClient(session, API_ID, API_HASH) as client:
        for title, html, labels in posts:
            if processed >= MAX_ITEMS_PER_RUN:
                print(f"Достигнут лимит {MAX_ITEMS_PER_RUN} за один запуск.")
                break
            if time.time() - start_time >= MAX_RUNTIME_SECONDS:
                print("Достигнут лимит времени работы, сохраняем прогресс и выходим.")
                break

            links, snippet = extract_gdrive_links(html)
            if not links:
                continue

            for kind, gid in links:
                if time.time() - start_time >= MAX_RUNTIME_SECONDS:
                    break

                key = f"{kind}:{gid}"
                if key in done:
                    continue

                tmp_dir = f"tmp_{gid}"
                os.makedirs(tmp_dir, exist_ok=True)
                try:
                    if kind == "file":
                        path = gdown.download(id=gid, output=tmp_dir + "/", quiet=False)
                        if path and os.path.exists(path):
                            caption = format_caption_with_gemini(title, path, snippet, labels)
                            await send_to_tg(client, path, caption)
                    elif kind == "folder":
                        url = f"https://drive.google.com/drive/folders/{gid}"
                        paths = gdown.download_folder(url, output=tmp_dir, quiet=False, use_cookies=False)
                        for path in paths or []:
                            if os.path.isfile(path):
                                caption = format_caption_with_gemini(title, path, snippet, labels)
                                await send_to_tg(client, path, caption)
                                await asyncio.sleep(0.5)

                    done.add(key)
                    save_state(done)
                    processed += 1
                    await asyncio.sleep(0.5)
                except Exception as e:
                    print(f"Ошибка на {key} ({title}): {e}")
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"Запуск завершён. Обработано за этот прогон: {processed} | Всего готово: {len(done)}")


if __name__ == "__main__":
    asyncio.run(main())
