import asyncio
import aiohttp
import logging
import os
import random
import sqlite3
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO

from PIL import Image, ImageDraw
from contextlib import closing
from datetime import date
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, FSInputFile
from aiogram.dispatcher.event.bases import SkipHandler

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sonya-pet")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "/tmp/sonya_business.sqlite3")
GROQ_API_KEY = os.getenv("GROQ_KEY", os.getenv("GROQ_API_KEY", "")).strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()
muted_chats = set()
business_history = defaultdict(list)

SHOP = {
    "🍎 Яблоко": {"price": 3, "kind": "food"},
    "🍗 Вкусный корм": {"price": 8, "kind": "food"},
    "🎾 Мячик": {"price": 12, "kind": "toy"},
    "🧸 Плюшевый мишка": {"price": 20, "kind": "toy"},
    "🛏️ Мягкая лежанка": {"price": 25, "kind": "furniture"},
    "🌼 Цветок для комнаты": {"price": 18, "kind": "furniture"},
    "🎀 Бантик": {"price": 15, "kind": "clothes"},
    "🧣 Шарфик": {"price": 18, "kind": "clothes"},
}
QUESTS = [
    ("feed", "Покорми питомца", 8),
    ("play", "Поиграй с питомцем", 8),
    ("sleep", "Дай питомцу отдохнуть", 8),
]


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS pets (
            user_id INTEGER PRIMARY KEY, pet_name TEXT NOT NULL DEFAULT 'Соня',
            level INTEGER NOT NULL DEFAULT 1, xp INTEGER NOT NULL DEFAULT 0,
            hunger INTEGER NOT NULL DEFAULT 25, happiness INTEGER NOT NULL DEFAULT 80,
            energy INTEGER NOT NULL DEFAULT 80, coins INTEGER NOT NULL DEFAULT 20,
            cleanliness INTEGER NOT NULL DEFAULT 80, room_level INTEGER NOT NULL DEFAULT 1,
            streak INTEGER NOT NULL DEFAULT 0, last_daily TEXT, last_seen TEXT
        )""")
        # Migrate existing installations without deleting players' progress.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(pets)")}
        for name, definition in {
            "cleanliness": "INTEGER NOT NULL DEFAULT 80",
            "room_level": "INTEGER NOT NULL DEFAULT 1",
            "streak": "INTEGER NOT NULL DEFAULT 0",
            "last_daily": "TEXT",
            "last_seen": "TEXT",
        }.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE pets ADD COLUMN {name} {definition}")
        conn.execute("""CREATE TABLE IF NOT EXISTS inventory (
            user_id INTEGER NOT NULL, item TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, item)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS achievements (
            user_id INTEGER NOT NULL, code TEXT NOT NULL, title TEXT NOT NULL,
            PRIMARY KEY(user_id, code)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_progress (
            user_id INTEGER NOT NULL, day TEXT NOT NULL, action TEXT NOT NULL,
            PRIMARY KEY(user_id, day, action)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY, voice_enabled INTEGER NOT NULL DEFAULT 0,
            proactive_enabled INTEGER NOT NULL DEFAULT 0, interval_minutes INTEGER NOT NULL DEFAULT 10,
            last_proactive TEXT, chat_id INTEGER, business_connection_id TEXT
        )""")
        settings_columns = {r["name"] for r in conn.execute("PRAGMA table_info(user_settings)")}
        for name, definition in {
            "chat_id": "INTEGER",
            "business_connection_id": "TEXT",
        }.items():
            if name not in settings_columns:
                conn.execute(f"ALTER TABLE user_settings ADD COLUMN {name} {definition}")
        conn.execute("""CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pet_personality (
            user_id INTEGER PRIMARY KEY, feed_count INTEGER NOT NULL DEFAULT 0,
            play_count INTEGER NOT NULL DEFAULT 0, sleep_count INTEGER NOT NULL DEFAULT 0,
            wash_count INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pet_album (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            title TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pet_companions (
            user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT 'Пушистик',
            adopted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pet_outfits (
            user_id INTEGER PRIMARY KEY, item TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS adventure_visits (
            user_id INTEGER NOT NULL, place TEXT NOT NULL, visits INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, place)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS birthday_events (
            user_id INTEGER PRIMARY KEY, celebrated_at TEXT NOT NULL
        )""")
        conn.commit()


def get_pet(user_id: int):
    today = date.today().isoformat()
    with closing(db()) as conn:
        row = conn.execute("SELECT * FROM pets WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO pets(user_id, last_seen) VALUES(?, ?)", (user_id, today))
            conn.commit()
            row = conn.execute("SELECT * FROM pets WHERE user_id=?", (user_id,)).fetchone()
        p = dict(row)
        # Gentle daily needs decay, capped to avoid punishing long breaks.
        if p.get("last_seen") != today:
            days = 1
            if p.get("last_seen"):
                try:
                    days = min(3, max(1, (date.today() - date.fromisoformat(p["last_seen"])).days))
                except ValueError:
                    pass
            conn.execute(
                "UPDATE pets SET hunger=?, happiness=?, energy=?, cleanliness=?, last_seen=? WHERE user_id=?",
                (max(0, p["hunger"] - 8 * days), max(0, p["happiness"] - 4 * days),
                 min(100, p["energy"] + 5 * days), max(0, p["cleanliness"] - 5 * days), today, user_id)
            )
            conn.commit()
            row = conn.execute("SELECT * FROM pets WHERE user_id=?", (user_id,)).fetchone()
            p = dict(row)
        return p


def update_pet(user_id: int, **values):
    allowed = {"pet_name", "level", "xp", "hunger", "happiness", "energy", "coins",
               "cleanliness", "room_level", "streak", "last_daily", "last_seen"}
    values = {k: (max(0, min(100, v)) if k in {"hunger", "happiness", "energy", "cleanliness"} else v)
              for k, v in values.items() if k in allowed}
    if not values:
        return
    assignments = ", ".join(f"{key}=?" for key in values)
    with closing(db()) as conn:
        conn.execute(f"UPDATE pets SET {assignments} WHERE user_id=?", (*values.values(), user_id))
        conn.commit()


def add_xp(user_id: int, amount: int):
    p = get_pet(user_id)
    xp = p["xp"] + amount
    level = p["level"]
    while xp >= level * 25:
        xp -= level * 25
        level += 1
    update_pet(user_id, xp=xp, level=level)


def mark_action(user_id: int, action: str):
    today = date.today().isoformat()
    with closing(db()) as conn:
        conn.execute("INSERT OR IGNORE INTO daily_progress(user_id, day, action) VALUES(?,?,?)",
                     (user_id, today, action))
        conn.commit()


def inventory_text(user_id: int):
    with closing(db()) as conn:
        rows = conn.execute("SELECT item, quantity FROM inventory WHERE user_id=? AND quantity>0 ORDER BY item",
                            (user_id,)).fetchall()
    return "\n".join(f"• {escape(r['item'])} × {r['quantity']}" for r in rows) or "Пока пусто. Загляни в магазин!"


def main_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🐾 Мой питомец", callback_data="pet"),
         InlineKeyboardButton(text="🏠 Мой дом", callback_data="room")],
        [InlineKeyboardButton(text="🛍️ Магазин", callback_data="shop"),
         InlineKeyboardButton(text="🎒 Инвентарь", callback_data="inventory")],
        [InlineKeyboardButton(text="🎮 Мини-игра", callback_data="game"),
         InlineKeyboardButton(text="📋 Задания", callback_data="quests")],
        [InlineKeyboardButton(text="🎁 Ежедневный подарок", callback_data="daily"),
         InlineKeyboardButton(text="🏆 Достижения", callback_data="achievements")],
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings")],
        [InlineKeyboardButton(text="🧭 Приключения", callback_data="adventure"),
         InlineKeyboardButton(text="👗 Гардероб", callback_data="wardrobe")],
        [InlineKeyboardButton(text="📸 Фотоальбом", callback_data="album"),
         InlineKeyboardButton(text="🧩 Коллекции", callback_data="collections")],
        [InlineKeyboardButton(text="🐾 Друг Сони", callback_data="companion"),
         InlineKeyboardButton(text="🎂 Праздник", callback_data="birthday")],
    ])


def pet_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🍎 Покормить", callback_data="feed"),
         InlineKeyboardButton(text="🎾 Поиграть", callback_data="play")],
        [InlineKeyboardButton(text="😴 Отдых", callback_data="sleep"),
         InlineKeyboardButton(text="🧼 Помыть", callback_data="wash")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")],
    ])



def make_pet_image(p, action: str) -> BytesIO:
    """Draw a state-aware pet portrait for Telegram."""
    image = Image.new("RGB", (720, 720), (248, 239, 220))
    d = ImageDraw.Draw(image)
    d.rounded_rectangle((38, 38, 682, 682), radius=54, fill=(255, 250, 240), outline=(230, 211, 183), width=5)
    d.ellipse((135, 480, 585, 620), fill=(238, 224, 201))
    fur, dark = (244, 181, 111), (105, 70, 53)
    d.polygon([(205, 250), (215, 105), (330, 205)], fill=fur, outline=dark)
    d.polygon([(390, 205), (510, 105), (520, 250)], fill=fur, outline=dark)
    d.polygon([(231, 210), (226, 145), (286, 205)], fill=(226, 137, 139))
    d.polygon([(435, 205), (494, 145), (489, 210)], fill=(226, 137, 139))
    d.ellipse((170, 170, 550, 535), fill=fur, outline=dark, width=8)
    d.ellipse((265, 325, 295, 365), fill=dark)
    d.ellipse((425, 325, 455, 365), fill=dark)
    d.ellipse((275, 333, 283, 343), fill="white")
    d.ellipse((435, 333, 443, 343), fill="white")
    d.polygon([(345, 385), (375, 385), (360, 405)], fill=(177, 91, 91))
    d.arc((312, 392, 360, 435), 5, 120, fill=dark, width=5)
    d.arc((360, 392, 408, 435), 60, 175, fill=dark, width=5)
    d.ellipse((225, 390, 285, 425), fill=(239, 143, 137))
    d.ellipse((435, 390, 495, 425), fill=(239, 143, 137))
    if action == "feed":
        d.rounded_rectangle((285, 535, 435, 590), radius=22, fill=(120, 177, 207), outline=dark, width=5)
        d.ellipse((295, 520, 425, 560), fill=(205, 113, 83), outline=dark, width=4)
        label = "YUMMY!"
    elif action == "wash":
        for x, y, r in [(170, 285, 18), (520, 300, 22), (190, 450, 13), (500, 455, 15)]:
            d.ellipse((x-r, y-r, x+r, y+r), outline=(116, 190, 218), width=5)
        label = "FRESH & CLEAN"
    elif action == "sleep":
        d.arc((260, 310, 310, 365), 190, 350, fill=dark, width=6)
        d.arc((410, 310, 460, 365), 190, 350, fill=dark, width=6)
        d.text((500, 150), "Z z Z", fill=(116, 151, 190))
        label = "SWEET DREAMS"
    elif action == "play":
        d.ellipse((500, 520, 585, 605), fill=(235, 104, 104), outline=dark, width=5)
        d.arc((500, 520, 585, 605), 30, 210, fill="white", width=7)
        label = "SO MUCH FUN!"
    else:
        label = "HELLO!"
    d.text((235, 625), label, fill=dark, stroke_width=1)
    d.text((260, 75), "SONYA PET", fill=dark, stroke_width=1)
    bio = BytesIO()
    image.save(bio, format="PNG")
    bio.seek(0)
    return bio


def pet_text(p):
    mood = "😊 Радуется" if p["happiness"] >= 65 else "😐 Спокойный" if p["happiness"] >= 30 else "🥺 Грустит"
    return (
        f"🐾 <b>{escape(p['pet_name'])}</b> · {mood}\n"
        f"⭐ Уровень: {p['level']} · Опыт: {p['xp']}/{p['level'] * 25}\n"
        f"🍎 Сытость: {p['hunger']}/100\n💖 Настроение: {p['happiness']}/100\n"
        f"⚡ Энергия: {p['energy']}/100\n🧼 Чистота: {p['cleanliness']}/100\n"
        f"🪙 Монеты: {p['coins']}"
    )


async def show(call: CallbackQuery, text: str, keyboard=None):
    # Acknowledge the button quickly when possible. Telegram may expire callback
    # queries while the webhook is busy; that must not prevent the screen update.
    try:
        await call.answer()
    except Exception as exc:
        log.debug("Callback acknowledgement skipped: %s", exc)
    try:
        await call.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        await call.message.answer(text, reply_markup=keyboard)



async def ask_business_ai(chat_id: int, prompt: str) -> str:
    if not GROQ_API_KEY:
        return "ИИ не настроен: добавь GROQ_KEY в переменные Render."
    messages = [{
        "role": "system",
        "content": "Ты Соня — дружелюбный виртуальный питомец и помощник. Отвечай по-русски, коротко и естественно. Не выдавай себя за владельца Telegram-аккаунта."
    }]
    messages.extend(business_history[chat_id][-8:])
    messages.append({"role": "user", "content": prompt[:2000]})
    timeout = aiohttp.ClientTimeout(total=35)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            json={"model": GROQ_MODEL, "messages": messages, "temperature": 0.7, "max_tokens": 400},
        ) as response:
            data = await response.json(content_type=None)
            if response.status >= 400:
                logging.error("Groq business command failed: %s", str(data)[:400])
                return "Не удалось получить ответ от ИИ. Проверь GROQ_KEY."
            answer = data["choices"][0]["message"]["content"].strip()
    business_history[chat_id].extend([
        {"role": "user", "content": prompt[:2000]},
        {"role": "assistant", "content": answer},
    ])
    business_history[chat_id] = business_history[chat_id][-12:]
    return answer or "Мрр... я задумалась. Попробуй ещё раз! 🐾"


@dp.business_message(F.text.startswith("."))
async def business_commands(message: Message, bot: Bot):
    if not message.business_connection_id or not message.from_user:
        return
    try:
        connection = await bot.get_business_connection(message.business_connection_id)
    except Exception:
        logging.exception("Could not read Telegram Business connection")
        return
    if not connection or not connection.user or connection.user.id != message.from_user.id:
        await message.answer("Команды управления доступны владельцу бизнес-аккаунта.")
        return

    command = message.text.strip()
    chat_id = message.chat.id
    if command == ".help":
        await message.answer(
            "🐾 <b>SONYA PET Business</b>\n"
            "/start — открыть питомца\n/pet — показатели\n/help — помощь\n"
            ".groq — проверить ИИ\n.avto текст — ответить через ИИ\n"
            ".mute — включить/выключить ответы Сони в этом чате\n"
            ".spam 5 текст — до 15 сообщений только в этом чате."
        )
    elif command == ".groq":
        await message.answer(await ask_business_ai(chat_id, "Коротко представься как Соня."))
    elif command.startswith(".avto "):
        prompt = command[6:].strip()
        if prompt:
            await message.answer(await ask_business_ai(chat_id, prompt))
    elif command == ".mute":
        if chat_id in muted_chats:
            muted_chats.remove(chat_id)
            await message.answer("Автоответы Сони снова включены в этом чате.")
        else:
            muted_chats.add(chat_id)
            await message.answer("Автоответы Сони выключены в этом чате.")
    elif command.startswith(".spam "):
        parts = command.split(maxsplit=2)
        if len(parts) != 3:
            await message.answer("Формат: .spam 5 текст")
            return
        try:
            count = max(1, min(int(parts[1]), 15))
        except ValueError:
            await message.answer("Укажи число от 1 до 15.")
            return
        body = parts[2].strip()
        if not body:
            return
        for index in range(count):
            await message.answer(body)
            if index < count - 1:
                await asyncio.sleep(2)


@dp.business_message(CommandStart())
async def start(message: Message):
    update_settings(message.from_user.id, chat_id=message.chat.id,
                    business_connection_id=message.business_connection_id)
    p = get_pet(message.from_user.id)
    await message.answer("Привет! Это <b>SONYA PET 2.0</b> 🐾\nТвой питомец ждёт заботы, игр и новых приключений!\n\n"
                         + pet_text(p), reply_markup=main_keyboard())


@dp.business_message(Command("pet"))
async def pet_command(message: Message):
    update_settings(message.from_user.id, chat_id=message.chat.id,
                    business_connection_id=message.business_connection_id)
    await message.answer(pet_text(get_pet(message.from_user.id)), reply_markup=pet_keyboard())


@dp.business_message(Command("help"))
async def help_command(message: Message):
    update_settings(message.from_user.id, chat_id=message.chat.id,
                    business_connection_id=message.business_connection_id)
    await message.answer("<b>Команды SONYA PET</b>\n/start — главное меню\n/pet — питомец\n/help — помощь",
                         reply_markup=main_keyboard())


@dp.callback_query(F.data == "settings")
async def settings_screen(call: CallbackQuery):
    s = get_settings(call.from_user.id)
    voice = "включён" if s["voice_enabled"] else "выключен"
    proactive = "включены" if s["proactive_enabled"] else "выключены"
    await show(call, f"⚙️ <b>Настройки Сони</b>\n\n🔊 Голосовые ответы: {voice}\n💬 Сообщения по расписанию: {proactive}\n⏱ Интервал: {s['interval_minutes']} минут\n\nАвтосообщения выключены по умолчанию.", settings_keyboard(call.from_user.id))


@dp.callback_query(F.data == "setting:voice")
async def toggle_voice(call: CallbackQuery):
    s = get_settings(call.from_user.id)
    update_settings(call.from_user.id, voice_enabled=0 if s["voice_enabled"] else 1)
    await settings_screen(call)


@dp.callback_query(F.data == "setting:proactive")
async def toggle_proactive(call: CallbackQuery):
    s = get_settings(call.from_user.id)
    update_settings(call.from_user.id, proactive_enabled=0 if s["proactive_enabled"] else 1)
    await settings_screen(call)


@dp.callback_query(F.data.startswith("interval:"))
async def set_interval(call: CallbackQuery):
    minutes = int(call.data.split(":")[1])
    if minutes not in {10, 30, 60, 180}:
        await call.answer("Такого интервала нет.", show_alert=True)
        return
    update_settings(call.from_user.id, interval_minutes=minutes)
    await settings_screen(call)


@dp.callback_query(F.data == "menu")
async def menu(call: CallbackQuery):
    await show(call, "🐾 <b>Главное меню SONYA PET</b>\nВыбирай, чем займёмся!", main_keyboard())


@dp.callback_query(F.data == "pet")
async def pet_screen(call: CallbackQuery):
    await show(call, pet_text(get_pet(call.from_user.id)), pet_keyboard())


@dp.callback_query(F.data.in_({"feed", "play", "sleep", "wash"}))
async def pet_action(call: CallbackQuery):
    uid = call.from_user.id
    p = get_pet(uid)
    if call.data == "feed":
        if p["coins"] < 3:
            await call.answer("Не хватает монет на еду.", show_alert=True); return
        update_pet(uid, hunger=p["hunger"] + 22, happiness=p["happiness"] + 3, coins=p["coins"] - 3)
        answer = "🍎 Соня вкусно поела!"
    elif call.data == "play":
        if p["energy"] < 10:
            await call.answer("Соня устала. Пусть отдохнёт.", show_alert=True); return
        update_pet(uid, happiness=p["happiness"] + 12, energy=p["energy"] - 10,
                   hunger=p["hunger"] - 5, coins=p["coins"] + 2)
        answer = "🎾 Вы отлично поиграли! +2 монеты."
    elif call.data == "sleep":
        update_pet(uid, energy=p["energy"] + 25, happiness=p["happiness"] + 2)
        answer = "😴 Соня хорошенько отдохнула."
    else:
        update_pet(uid, cleanliness=100, coins=p["coins"] - 2 if p["coins"] >= 2 else p["coins"])
        answer = "🧼 Соня чистая и довольная!" if p["coins"] >= 2 else "🧼 Соня освежилась бесплатно."
    mark_action(uid, call.data)
    record_personality(uid, call.data)
    add_xp(uid, 3)
    updated = get_pet(uid)
    await show(call, answer + "\n\n" + pet_text(updated), pet_keyboard())
    photo = make_pet_image(updated, call.data)
    await call.message.answer_photo(photo=photo, caption=f"🐾 {escape(updated['pet_name'])} — {answer}")


@dp.callback_query(F.data == "shop")
async def shop(call: CallbackQuery):
    rows = [[InlineKeyboardButton(text=f"{name} — {item['price']}🪙", callback_data="buy:" + name)]
            for name, item in SHOP.items()]
    rows.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")])
    await show(call, "🛍️ <b>Магазин</b>\nВыбирай товары. Покупки сохраняются в инвентаре.", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("buy:"))
async def buy(call: CallbackQuery):
    name = call.data[4:]
    item = SHOP.get(name)
    if not item:
        await call.answer("Товар не найден.", show_alert=True); return
    p = get_pet(call.from_user.id)
    if p["coins"] < item["price"]:
        await call.answer("Не хватает монет.", show_alert=True); return
    update_pet(call.from_user.id, coins=p["coins"] - item["price"])
    with closing(db()) as conn:
        conn.execute("""INSERT INTO inventory(user_id,item,quantity) VALUES(?,?,1)
                        ON CONFLICT(user_id,item) DO UPDATE SET quantity=quantity+1""",
                     (call.from_user.id, name))
        conn.commit()
    await show(call, f"✅ Куплено: {escape(name)}!\n\n🪙 Осталось: {p['coins'] - item['price']}", main_keyboard())


@dp.callback_query(F.data == "inventory")
async def inventory(call: CallbackQuery):
    await show(call, "🎒 <b>Твой инвентарь</b>\n" + inventory_text(call.from_user.id), main_keyboard())


@dp.callback_query(F.data == "room")
async def room(call: CallbackQuery):
    p = get_pet(call.from_user.id)
    with closing(db()) as conn:
        rows = conn.execute("SELECT item, quantity FROM inventory WHERE user_id=? AND quantity>0 AND item IN (?,?)",
                            (call.from_user.id, "🛏️ Мягкая лежанка", "🌼 Цветок для комнаты")).fetchall()
    decor = "\n".join(f"• {r['item']} × {r['quantity']}" for r in rows) or "Пока пустовато. Купи мебель в магазине!"
    await show(call, f"🏠 <b>Дом Сони</b>\nУровень комнаты: {p['room_level']}\n\nУкрашения:\n{decor}",
               InlineKeyboardMarkup(inline_keyboard=[
                   [InlineKeyboardButton(text="🪴 Улучшить комнату — 30🪙", callback_data="upgrade_room")],
                   [InlineKeyboardButton(text="🛍️ В магазин", callback_data="shop")],
                   [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")]]))


@dp.callback_query(F.data == "upgrade_room")
async def upgrade_room(call: CallbackQuery):
    p = get_pet(call.from_user.id)
    if p["coins"] < 30:
        await call.answer("Нужно 30 монет.", show_alert=True); return
    update_pet(call.from_user.id, coins=p["coins"] - 30, room_level=p["room_level"] + 1)
    await show(call, f"🎉 Комната улучшена до уровня {p['room_level'] + 1}!", main_keyboard())


@dp.callback_query(F.data == "daily")
async def daily(call: CallbackQuery):
    uid = call.from_user.id
    p = get_pet(uid)
    today = date.today().isoformat()
    if p["last_daily"] == today:
        await call.answer("Подарок на сегодня уже получен. Загляни завтра!", show_alert=True); return
    streak = p["streak"] + 1 if p["last_daily"] else 1
    reward = min(10 + streak * 2, 40)
    update_pet(uid, coins=p["coins"] + reward, streak=streak, last_daily=today)
    await show(call, f"🎁 Ежедневный подарок получен!\n🪙 +{reward} монет\n🔥 Серия дней: {streak}", main_keyboard())


@dp.callback_query(F.data == "quests")
async def quests(call: CallbackQuery):
    uid = call.from_user.id
    today = date.today().isoformat()
    with closing(db()) as conn:
        done = {r["action"] for r in conn.execute("SELECT action FROM daily_progress WHERE user_id=? AND day=?",
                                                  (uid, today)).fetchall()}
    lines = ["📋 <b>Задания на сегодня</b>"]
    for action, title, reward in QUESTS:
        lines.append(("✅ " if action in done else "▫️ ") + f"{title} — {reward}🪙")
    if all(action in done for action, _, _ in QUESTS):
        lines.append("\n🌟 Все задания выполнены! Забери ежедневный подарок в меню.")
    await show(call, "\n".join(lines), main_keyboard())


@dp.callback_query(F.data == "game")
async def game(call: CallbackQuery):
    n = random.randint(1, 3)
    # The answer is encoded in callback data; each round is a quick guess.
    buttons = [[InlineKeyboardButton(text=str(i), callback_data=f"guess:{n}:{i}") for i in range(1, 4)]]
    buttons.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")])
    await show(call, "🎮 <b>Угадай число!</b>\nЯ загадала число от 1 до 3. Угадаешь — получишь 10 монет.", InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("guess:"))
async def guess(call: CallbackQuery):
    _, secret, choice = call.data.split(":")
    p = get_pet(call.from_user.id)
    if secret == choice:
        update_pet(call.from_user.id, coins=p["coins"] + 10)
        add_xp(call.from_user.id, 5)
        msg = "🎉 Верно! +10 монет и +5 опыта!"
    else:
        msg = f"Почти! Я загадала {secret}. Попробуй ещё раз."
    await show(call, msg, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Ещё раунд", callback_data="game")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")]]))


@dp.callback_query(F.data == "achievements")
async def achievements(call: CallbackQuery):
    uid = call.from_user.id
    p = get_pet(uid)
    earned = []
    candidates = [
        ("first_feed", "🍎 Первое кормление", p["hunger"] > 25),
        ("level_3", "⭐ Уровень 3", p["level"] >= 3),
        ("rich", "🪙 Богач — 100 монет", p["coins"] >= 100),
        ("clean", "🧼 Чистюля", p["cleanliness"] == 100),
        ("room_2", "🏠 Уютный дом", p["room_level"] >= 2),
    ]
    with closing(db()) as conn:
        for code, title, condition in candidates:
            if condition:
                conn.execute("INSERT OR IGNORE INTO achievements(user_id,code,title) VALUES(?,?,?)",
                             (uid, code, title))
        rows = conn.execute("SELECT title FROM achievements WHERE user_id=? ORDER BY title", (uid,)).fetchall()
        conn.commit()
    earned = [r["title"] for r in rows]
    await show(call, "🏆 <b>Достижения</b>\n" + ("\n".join("✅ " + t for t in earned) if earned else "Пока нет наград. Продолжай играть!"),
               main_keyboard())






def record_personality(user_id: int, action: str):
    column = {"feed": "feed_count", "play": "play_count",
              "sleep": "sleep_count", "wash": "wash_count"}.get(action)
    if not column:
        return
    with closing(db()) as conn:
        conn.execute("INSERT OR IGNORE INTO pet_personality(user_id) VALUES(?)", (user_id,))
        conn.execute(f"UPDATE pet_personality SET {column}={column}+1 WHERE user_id=?", (user_id,))
        conn.commit()


def personality_label(user_id: int) -> str:
    with closing(db()) as conn:
        row = conn.execute("SELECT * FROM pet_personality WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return "любопытная и дружелюбная"
    scores = {
        "ласковая и общительная": row["play_count"] + row["feed_count"],
        "спокойная и мечтательная": row["sleep_count"] * 2,
        "аккуратная и внимательная": row["wash_count"] * 2,
    }
    return max(scores, key=scores.get) if max(scores.values()) else "любопытная и дружелюбная"


@dp.callback_query(F.data == "adventure")
async def adventure_screen(call: CallbackQuery):
    rows = [
        [InlineKeyboardButton(text="🌲 Волшебный лес", callback_data="explore:forest")],
        [InlineKeyboardButton(text="🏖️ Солнечный пляж", callback_data="explore:beach")],
        [InlineKeyboardButton(text="🏙️ Город чудес", callback_data="explore:city")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")],
    ]
    await show(call, "🧭 <b>Приключения Сони</b>\nВыбери место для маленькой прогулки. Иногда там встречаются сюрпризы!", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("explore:"))
async def explore(call: CallbackQuery):
    uid = call.from_user.id
    place = call.data.split(":", 1)[1]
    places = {
        "forest": ("Волшебный лес", ["Соня нашла блестящий листик 🍃", "На тропинке лежала звёздная пуговица ✨", "Весёлый зайчик поделился ягодами 🍓"]),
        "beach": ("Солнечный пляж", ["Соня обнаружила красивую ракушку 🐚", "Морской ветер принёс открытку 💌", "На песке нашёлся гладкий цветной камешек 💎"]),
        "city": ("Город чудес", ["Соня заглянула в уютную кондитерскую 🧁", "Добрый уличный музыкант подарил наклейку 🎵", "Соня заметила необычный фонарик 🏮"]),
    }
    if place not in places:
        await call.answer("Это место пока закрыто.", show_alert=True)
        return
    title, events = places[place]
    event = random.choice(events)
    reward = random.randint(4, 9)
    p = get_pet(uid)
    update_pet(uid, coins=p["coins"] + reward, happiness=p["happiness"] + 5)
    with closing(db()) as conn:
        conn.execute("""INSERT INTO adventure_visits(user_id,place,visits) VALUES(?,?,1)
                        ON CONFLICT(user_id,place) DO UPDATE SET visits=visits+1""", (uid, place))
        conn.execute("INSERT INTO pet_album(user_id,title,note) VALUES(?,?,?)",
                     (uid, title, event))
        conn.commit()
    add_xp(uid, 4)
    await show(call, f"🌟 <b>{title}</b>\n{event}\n\n🪙 Соня принесла домой {reward} монет!\n📸 Воспоминание добавлено в фотоальбом.", InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Ещё прогулка", callback_data="adventure")],
        [InlineKeyboardButton(text="📸 Фотоальбом", callback_data="album")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")],
    ]))
    await call.message.answer_photo(photo=make_pet_image(get_pet(uid), "play"),
                                    caption=f"📸 {escape(title)} — {event}")



@dp.callback_query(F.data == "album")
async def album(call: CallbackQuery):
    with closing(db()) as conn:
        rows = conn.execute("SELECT title,note,created_at FROM pet_album WHERE user_id=? ORDER BY id DESC LIMIT 10",
                            (call.from_user.id,)).fetchall()
    if rows:
        lines = ["📸 <b>Фотоальбом Сони</b>"]
        for row in rows:
            lines.append(f"\n🌟 <b>{escape(row['title'])}</b>\n{escape(row['note'])}")
        body = "\n".join(lines)
    else:
        body = "📸 <b>Фотоальбом пока пуст</b>\nСходи с Соней в приключение — первое воспоминание появится здесь!"
    await show(call, body, main_keyboard())


@dp.callback_query(F.data == "wardrobe")
async def wardrobe(call: CallbackQuery):
    uid = call.from_user.id
    with closing(db()) as conn:
        rows = conn.execute("SELECT item,quantity FROM inventory WHERE user_id=? AND quantity>0 AND item IN (?,?)",
                            (uid, "🎀 Бантик", "🧣 Шарфик")).fetchall()
        worn = conn.execute("SELECT item FROM pet_outfits WHERE user_id=?", (uid,)).fetchone()
    if rows:
        buttons = [[InlineKeyboardButton(text=f"Надеть {r['item']}", callback_data="wear:" + r["item"])] for r in rows]
        buttons.append([InlineKeyboardButton(text="✨ Снять аксессуар", callback_data="wear:none")])
        buttons.append([InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")])
        detail = "\n".join(f"• {escape(r['item'])} × {r['quantity']}" for r in rows)
    else:
        buttons = [[InlineKeyboardButton(text="🛍️ Открыть магазин", callback_data="shop")],
                   [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")]]
        detail = "Аксессуаров пока нет. Купи бантик в магазине!"
    current = f"\n\nСейчас надето: {escape(worn['item'])}" if worn else "\n\nСейчас без аксессуара."
    await show(call, "👗 <b>Гардероб Сони</b>\n" + detail + current, InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("wear:"))
async def wear_item(call: CallbackQuery):
    item = call.data.split(":", 1)[1]
    uid = call.from_user.id
    with closing(db()) as conn:
        if item == "none":
            conn.execute("DELETE FROM pet_outfits WHERE user_id=?", (uid,))
            text = "Соня сняла аксессуар и теперь отдыхает в своём обычном образе."
        else:
            owned = conn.execute("SELECT quantity FROM inventory WHERE user_id=? AND item=?",
                                 (uid, item)).fetchone()
            if not owned or owned["quantity"] <= 0:
                await call.answer("Такого аксессуара нет в инвентаре.", show_alert=True)
                return
            conn.execute("""INSERT INTO pet_outfits(user_id,item) VALUES(?,?)
                            ON CONFLICT(user_id) DO UPDATE SET item=excluded.item""", (uid, item))
            text = f"✨ Соня надела {escape(item)}!"
        conn.commit()
    await show(call, text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👗 Гардероб", callback_data="wardrobe")],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")],
    ]))


@dp.callback_query(F.data == "collections")
async def collections(call: CallbackQuery):
    with closing(db()) as conn:
        rows = conn.execute("SELECT item,quantity FROM inventory WHERE user_id=? AND quantity>0 ORDER BY item",
                            (call.from_user.id,)).fetchall()
        places = conn.execute("SELECT COUNT(*) AS n FROM adventure_visits WHERE user_id=?",
                              (call.from_user.id,)).fetchone()["n"]
    count = sum(r["quantity"] for r in rows)
    lines = ["🧩 <b>Коллекции</b>", f"🎒 Предметов собрано: {count}", f"🗺️ Исследовано мест: {places}/3", ""]
    lines.extend(f"• {escape(r['item'])} × {r['quantity']}" for r in rows)
    if not rows:
        lines.append("Пока нет предметов — загляни в магазин!")
    await show(call, "\n".join(lines), main_keyboard())


@dp.callback_query(F.data == "companion")
async def companion(call: CallbackQuery):
    uid = call.from_user.id
    with closing(db()) as conn:
        row = conn.execute("SELECT name FROM pet_companions WHERE user_id=?", (uid,)).fetchone()
    if row:
        await show(call, f"🐾 У Сони уже есть маленький друг — <b>{escape(row['name'])}</b>!\nОни вместе исследуют дом и радуются твоим приключениям.", main_keyboard())
        return
    p = get_pet(uid)
    if p["coins"] < 50:
        await show(call, "🐾 Второй питомец пока ждёт! Для его появления нужно 50 монет. Их можно заработать в играх и приключениях.", main_keyboard())
        return
    update_pet(uid, coins=p["coins"] - 50)
    with closing(db()) as conn:
        conn.execute("INSERT OR IGNORE INTO pet_companions(user_id,name) VALUES(?,?)", (uid, "Пушистик"))
        conn.commit()
    await show(call, "🎉 Знакомься, это Пушистик — новый друг Сони! Теперь дома стало ещё веселее.", main_keyboard())


@dp.callback_query(F.data == "birthday")
async def birthday(call: CallbackQuery):
    uid = call.from_user.id
    today = date.today()
    with closing(db()) as conn:
        row = conn.execute("SELECT celebrated_at FROM birthday_events WHERE user_id=?", (uid,)).fetchone()
        if row:
            try:
                last = date.fromisoformat(row["celebrated_at"])
            except ValueError:
                last = today
            if (today - last).days < 30:
                await call.answer("Праздник уже был недавно! Следующий можно устроить позже 🎈", show_alert=True)
                return
        conn.execute("""INSERT INTO birthday_events(user_id,celebrated_at) VALUES(?,?)
                        ON CONFLICT(user_id) DO UPDATE SET celebrated_at=excluded.celebrated_at""",
                     (uid, today.isoformat()))
        conn.execute("INSERT INTO pet_album(user_id,title,note) VALUES(?,?,?)",
                     (uid, "Праздник Сони", "Шарики, угощения и весёлый день! 🎂"))
        conn.commit()
    p = get_pet(uid)
    update_pet(uid, happiness=p["happiness"] + 15, coins=p["coins"] + 15)
    await show(call, "🎂 <b>У Сони праздник!</b>\n🎈 В комнате появились шарики, а Соня получила праздничное угощение.\n🪙 Бонус: +15 монет!\n📸 Момент сохранён в фотоальбом.", main_keyboard())



def get_settings(user_id: int):
    with closing(db()) as conn:
        conn.execute("INSERT OR IGNORE INTO user_settings(user_id) VALUES(?)", (user_id,))
        row = conn.execute("SELECT * FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
        conn.commit()
    return dict(row)


def update_settings(user_id: int, **values):
    allowed = {"voice_enabled", "proactive_enabled", "interval_minutes", "last_proactive",
               "chat_id", "business_connection_id"}
    values = {k: v for k, v in values.items() if k in allowed}
    if not values:
        return
    get_settings(user_id)
    assignments = ", ".join(f"{key}=?" for key in values)
    with closing(db()) as conn:
        conn.execute(f"UPDATE user_settings SET {assignments} WHERE user_id=?",
                     (*values.values(), user_id))
        conn.commit()


def settings_keyboard(user_id: int):
    s = get_settings(user_id)
    voice = "🔊 Голос: ВКЛ" if s["voice_enabled"] else "🔇 Голос: ВЫКЛ"
    proactive = "💬 Сообщения: ВКЛ" if s["proactive_enabled"] else "💬 Сообщения: ВЫКЛ"
    intervals = [10, 30, 60, 180]
    rows = [
        [InlineKeyboardButton(text=voice, callback_data="setting:voice")],
        [InlineKeyboardButton(text=proactive, callback_data="setting:proactive")],
        [InlineKeyboardButton(text=f"{'✓ ' if s['interval_minutes']==m else ''}{m} мин", callback_data=f"interval:{m}")
         for m in intervals],
        [InlineKeyboardButton(text="⬅️ Меню", callback_data="menu")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_voice_text(chat_id: int, text: str, business_connection_id: str | None = None):
    if not bot:
        return False

    # Edge TTS may occasionally close its websocket before returning audio.
    # Retry with another Russian voice before giving up.
    voices = ("ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural")
    last_error = None
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        path = tmp.name
    try:
        import edge_tts
        for attempt in range(4):
            voice = voices[attempt % len(voices)]
            try:
                if os.path.exists(path):
                    os.unlink(path)
                communicate = edge_tts.Communicate(
                    text[:900], voice, rate="+0%", volume="+0%"
                )
                await asyncio.wait_for(communicate.save(path), timeout=25)
                if not os.path.exists(path) or os.path.getsize(path) < 1000:
                    raise RuntimeError("TTS returned an empty audio file")
                await bot.send_voice(
                    chat_id=chat_id,
                    voice=FSInputFile(path, filename="sonya.mp3"),
                    business_connection_id=business_connection_id,
                )
                log.info("Voice reply sent to chat %s using %s", chat_id, voice)
                return True
            except Exception as exc:
                last_error = exc
                log.warning(
                    "TTS attempt %s/4 failed for chat %s with %s: %s",
                    attempt + 1, chat_id, voice, exc
                )
                if attempt < 3:
                    await asyncio.sleep(1.5 * (attempt + 1))
        log.error("All TTS attempts failed for chat %s: %r", chat_id, last_error)
        return False
    except ImportError:
        log.exception("edge-tts is not installed")
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


PROACTIVE_MESSAGES = [
    "Привет! Я тут немного помечтала о нашем следующем приключении 🐾",
    "Как насчёт небольшой игры? Я готова повеселиться 🎾",
    "У меня сегодня отличное настроение! Расскажешь, как твои дела? 💖",
    "Давай когда-нибудь украсим мой домик ещё уютнее 🏠",
    "Мрр! Я просто заглянула пожелать тебе хорошего дня 🌼",
    "Кажется, нам пора придумать новое приключение! ✨",
]


async def proactive_message_loop():
    while True:
        try:
            if bot:
                now = datetime.now(timezone.utc)
                with closing(db()) as conn:
                    rows = conn.execute(
                        "SELECT user_id, interval_minutes, last_proactive, chat_id, business_connection_id FROM user_settings WHERE proactive_enabled=1 AND chat_id IS NOT NULL AND business_connection_id IS NOT NULL"
                    ).fetchall()
                for row in rows:
                    due = True
                    if row["last_proactive"]:
                        try:
                            last = datetime.fromisoformat(row["last_proactive"])
                            due = (now - last).total_seconds() >= row["interval_minutes"] * 60
                        except ValueError:
                            due = True
                    if due:
                        message_text = random.choice(PROACTIVE_MESSAGES)
                        try:
                            await bot.send_message(
                                chat_id=row["chat_id"],
                                text=message_text,
                                business_connection_id=row["business_connection_id"],
                            )
                            update_settings(row["user_id"], last_proactive=now.isoformat())
                            if get_settings(row["user_id"])["voice_enabled"]:
                                await send_voice_text(
                                    row["chat_id"], message_text, row["business_connection_id"]
                                )
                        except Exception as exc:
                            log.warning("Proactive message failed for chat %s: %s", row["chat_id"], exc)
        except Exception:
            log.exception("Proactive message loop failed")
        await asyncio.sleep(30)


def load_chat_history(user_id: int, limit: int = 12):
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT role, content FROM chat_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit)
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def save_chat_message(user_id: int, role: str, content: str):
    with closing(db()) as conn:
        conn.execute("INSERT INTO chat_history(user_id, role, content) VALUES(?,?,?)",
                     (user_id, role, content[:4000]))
        conn.execute("""DELETE FROM chat_history WHERE user_id=? AND id NOT IN
                        (SELECT id FROM chat_history WHERE user_id=? ORDER BY id DESC LIMIT 30)""",
                     (user_id, user_id))
        conn.commit()


@dp.business_message(Command("forgetchat"))
async def forget_chat(message: Message):
    with closing(db()) as conn:
        conn.execute("DELETE FROM chat_history WHERE user_id=?", (message.from_user.id,))
        conn.commit()
    await message.answer("🧠 Я очистила историю наших разговоров. Начнём с чистого листа!")


@dp.business_message(F.text & ~F.text.startswith("/"))
async def talk_to_sonya(message: Message):
    if message.chat.id in muted_chats:
        return
    update_settings(message.from_user.id, chat_id=message.chat.id,
                    business_connection_id=message.business_connection_id)
    if not GROQ_API_KEY:
        await message.answer(
            "🐾 Я пока не подключила свои мысли! Добавь GROQ_KEY в переменные Render, "
            "и мы сможем болтать.\n\nКоманда для очистки памяти: /forgetchat"
        )
        return

    p = get_pet(message.from_user.id)
    mood = "радостная" if p["happiness"] >= 65 else "спокойная" if p["happiness"] >= 30 else "грустная"
    system_prompt = (
        "Ты Соня — дружелюбный виртуальный питомец в Telegram-игре SONYA PET. "
        "Ты говоришь по-русски, тепло, живо и естественно, иногда используешь эмодзи. "
        "Ты не называешь себя ChatGPT или моделью. Ты можешь шутить, задавать вопросы, "
        "поддерживать беседу и предлагать игровые действия. Не утверждай, что видишь "
        "реальный мир или можешь выполнять действия вне игры. Отвечай обычно коротко. "
        f"Твои игровые показатели сейчас: настроение {mood} ({p['happiness']}/100), "
        f"сытость {p['hunger']}/100, энергия {p['energy']}/100, уровень {p['level']}. "
        f"Твоя черта характера: {personality_label(message.from_user.id)}. "
        "Учитывай эти показатели в разговоре, но не дави на игрока и не заставляй его "
        "постоянно заходить в игру. Не проси личные данные."
    )
    history = load_chat_history(message.from_user.id)
    history.append({"role": "user", "content": message.text[:2000]})
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": system_prompt}, *history],
        "temperature": 0.8,
        "max_tokens": 450,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=35)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json=payload,
            ) as response:
                data = await response.json(content_type=None)
                if response.status >= 400:
                    log.error("Groq API returned HTTP %s: %s", response.status,
                              str(data.get("error", data))[:500])
                    await message.answer("🐾 У меня сейчас не получается ответить. Попробуй чуть позже!")
                    return
        answer = data["choices"][0]["message"]["content"].strip()
        if not answer:
            answer = "Мрр... я задумалась. Скажи что-нибудь ещё? 🐾"
        save_chat_message(message.from_user.id, "user", message.text)
        save_chat_message(message.from_user.id, "assistant", answer)
        await message.answer(escape(answer))
        if get_settings(message.from_user.id)["voice_enabled"]:
            await send_voice_text(message.chat.id, answer, message.business_connection_id)
    except asyncio.TimeoutError:
        await message.answer("🐾 Я задумалась слишком надолго. Попробуй ещё раз!")
    except Exception:
        log.exception("Groq chat request failed")
        await message.answer("🐾 Что-то пошло не так с моими мыслями. Попробуй позже!")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Add it in Render Environment.")
    init_db()
    if not bot:
        raise RuntimeError("Telegram bot could not be initialized.")
    proactive_task = asyncio.create_task(proactive_message_loop())
    try:
        logging.info("SONYA PET Business bot starting")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        proactive_task.cancel()
        try:
            await proactive_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
