import asyncio
import logging
import os
from collections import defaultdict

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_KEY = os.getenv("GROQ_KEY")
GROQ_MODEL = "openai/gpt-oss-120b"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()
muted_chats = set()
history = defaultdict(list)


async def ask_groq(chat_id: int, prompt: str) -> str:
    if not GROQ_KEY:
        return "ИИ пока не настроен: добавь GROQ_KEY в переменные окружения Render."
    messages = [
        {"role": "system", "content": "Ты дружелюбный помощник в Telegram Business. Честно говори, что отвечаешь как ИИ-ассистент, не выдавай себя за владельца аккаунта."}
    ]
    messages.extend(history[chat_id][-8:])
    messages.append({"role": "user", "content": prompt})
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"},
            json={"model": GROQ_MODEL, "messages": messages, "temperature": 0.7},
        ) as response:
            data = await response.json()
            if response.status >= 400:
                logging.error("Groq API error: %s", data)
                return "Не удалось получить ответ от ИИ. Проверь GROQ_KEY и доступность модели."
            answer = data["choices"][0]["message"]["content"].strip()
    history[chat_id].append({"role": "user", "content": prompt})
    history[chat_id].append({"role": "assistant", "content": answer})
    history[chat_id] = history[chat_id][-12:]
    return answer


async def is_owner(bot: Bot, message: Message) -> bool:
    connection_id = message.business_connection_id
    if not connection_id:
        return False
    connection = await bot.get_business_connection(connection_id)
    return bool(connection and connection.user and message.from_user and
                connection.user.id == message.from_user.id)


@dp.business_message()
async def handle_business_message(message: Message, bot: Bot):
    if not message.text or not message.business_connection_id:
        return
    if not await is_owner(bot, message):
        return

    text = message.text.strip()
    chat_id = message.chat.id

    if text == ".help":
        await bot.send_message(
            chat_id,
            "Команды:\n.groq — проверить ИИ\n.avto текст — ответить через ИИ\n"
            ".spam 5 текст — отправить до 15 сообщений в этот чат\n"
            ".mute — включить/выключить автоответы для этого чата",
            business_connection_id=message.business_connection_id,
        )
    elif text == ".groq":
        answer = await ask_groq(chat_id, "Коротко представься.")
        await bot.send_message(chat_id, answer, business_connection_id=message.business_connection_id)
    elif text.startswith(".avto "):
        prompt = text[6:].strip()
        if prompt:
            answer = await ask_groq(chat_id, prompt)
            await bot.send_message(chat_id, answer, business_connection_id=message.business_connection_id)
    elif text == ".mute":
        if chat_id in muted_chats:
            muted_chats.remove(chat_id)
            reply = "Автоответы снова включены."
        else:
            muted_chats.add(chat_id)
            reply = "Автоответы выключены для этого чата."
        await bot.send_message(chat_id, reply, business_connection_id=message.business_connection_id)
    elif text.startswith(".spam "):
        parts = text.split(maxsplit=2)
        if len(parts) != 3:
            return
        try:
            count = int(parts[1])
        except ValueError:
            return
        count = max(1, min(count, 15))
        body = parts[2].strip()
        if not body:
            return
        for index in range(count):
            await bot.send_message(
                chat_id, body,
                business_connection_id=message.business_connection_id,
            )
            if index < count - 1:
                await asyncio.sleep(2)


@dp.business_message(F.text)
async def auto_reply(message: Message, bot: Bot):
    if not message.business_connection_id or not message.text:
        return
    if message.chat.id in muted_chats:
        return
    # Incoming customer messages are intentionally not answered automatically.
    # The owner can explicitly use .avto <text> to request an AI reply.


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Add it in Render Environment.")
    bot = Bot(BOT_TOKEN)
    logging.info("Business bot starting")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
