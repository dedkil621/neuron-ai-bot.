# Sonya Business Bot

Telegram Business helper bot.

## Render environment variables
- `BOT_TOKEN`: token from @BotFather
- `GROQ_KEY`: Groq API key

Never commit tokens or API keys to this repository.

## Runtime
Python 3.11+
Build command: `pip install -r requirements.txt`
Start command: `python main.py`

This bot uses Telegram long polling and should run as a Render Background Worker.
The AI identifies itself as an AI assistant. The `.spam` command is limited to 15 messages in one chat with a delay.
