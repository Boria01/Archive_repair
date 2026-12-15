import os
import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STR = os.environ["SESSION_STRING"]  # имя секрета со строкой сессии
CHANNEL = os.environ["TARGET_CHANNEL"]      # @username или -100...

# Если CHANNEL передаётся числовым ID вроде "-1001234567890", приводим к int:
if CHANNEL.lstrip("-").isdigit():
    CHANNEL = int(CHANNEL)

async def main():
    async with TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH) as client:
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

if __name__ == "__main__":
    asyncio.run(main())
