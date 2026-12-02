# Kristina Companion Bot (SFW 18+ + Lava.top)

Отдельный коммерческий Telegram-бот в режиме мягкого SFW-флирта (18+) поверх [`kristina-brain-core`](https://github.com/donjonson-hash/kristina-brain-core) (`v1.5.2`) с биллингом через Lava.top (Web-to-Bot deep link `/start sub_<token>`).

## Быстрый старт

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # заполнить COMPANION_TELEGRAM_TOKEN, LLM_API_KEY, LAVA_WEBHOOK_SECRET
python3 bot.py
```

Отдельно запустить приёмник вебхуков Lava.top:

```bash
python3 lava_webhook_server.py
```
