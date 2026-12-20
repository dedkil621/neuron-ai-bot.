# SONYA PET Business

SONYA PET game adapted to work inside Telegram Business chats.

## Features
- Pet stats, feeding, playing, resting and washing
- Shop, inventory, room upgrades and accessories
- Daily rewards, quests, mini-game and achievements
- Adventures, photo album, collections, companion and birthday event
- Russian AI chat through Groq
- Optional voice replies and opt-in scheduled messages
- Business controls: `.help`, `.groq`, `.avto текст`, `.mute`, `.spam`

Each customer chat has its own pet progress, keyed by the customer's Telegram user ID.

## Render environment variables
- `BOT_TOKEN`: token from @BotFather
- `GROQ_KEY`: Groq API key
- `GROQ_MODEL`: optional; defaults to `openai/gpt-oss-120b`
- `DB_PATH`: optional SQLite file path; defaults to `/tmp/sonya_business.sqlite3`

Never commit tokens or API keys to this repository.

## Telegram Business setup
Connect this bot in Telegram Settings → Telegram Business → Chatbots. Grant the permissions needed to read incoming messages and reply on behalf of the business account.

## Runtime
Python 3.11+
Build command: `pip install -r requirements.txt`
Start command: `python main.py`

This project uses Telegram long polling and must run as a Render Background Worker.
The Render Blueprint uses the Starter worker plan.
