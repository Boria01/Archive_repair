import os
import sys
import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STR = os.environ["SESSION_STRING"]
CHANNEL = os.environ["TARGET_CHANNEL_ID"].strip()

if not CHANNEL:
    print("ОШИБКА: Переменная TARGET_CHANNEL_ID пустая!")
    sys.exit(1)

if CHANNEL.lstrip("-").isdigit():
    CHANNEL = int(CHANNEL)

async def main():
    client = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        print("ОШИБКА: Сессия не авторизована (проверь TG_SESSION)")
        sys.exit(1)

    print(f"Подключились. Начинаю очистку канала: {CHANNEL}")
    batch = []
    deleted = 0
    async for msg in client.iter_messages(CHANNEL):
        batch.append(msg.id)
        if len(batch) == 100:
            await client.delete_messages(CHANNEL, batch)
            deleted += len(batch)
            print(f"Удалено: {deleted}")
            batch.clear()
            await asyncio.sleep(1.5)
    if batch:
        await client.delete_messages(CHANNEL, batch)
        deleted += len(batch)
    print(f"Готово. Всего удалено постов: {deleted}")
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
