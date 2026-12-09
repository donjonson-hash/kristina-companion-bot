# Kristina Companion Bot (SFW 18+ + Lava.top)

Отдельный коммерческий Telegram-бот в режиме мягкого SFW-флирта (18+) поверх [`kristina-brain-core`](https://github.com/donjonson-hash/kristina-brain-core) (`v1.5.2`) с биллингом через Lava.top (Web-to-Bot deep link `/start sub_<token>`).

## Мозг: встроенный движок или облако BrainEngine

`COMPANION_BRAIN_BACKEND` выбирает, где живёт мозг Кристины (ADR-0005):

- `local` (по умолчанию) — встроенный `kristina-brain-core`, состояние в `COMPANION_BRAIN_DB`.
- `cloud` — облако BrainEngine через SDK `brainengine-sdk` (`BRAINENGINE_URL`, по умолчанию `http://127.0.0.1:8080`, и ключ тенанта в `BRAINENGINE_API_KEY`). Бот сам оценивает реплику своим аппрайзером и отправляет оценку целиком; характер Кристины записывается при старте как персонаж `__default__` тенанта. Тексты и истории людей из её жизни — контент бота: они в `COMPANION_LIFE_DB`.

`COMPANION_ADAPTIVE_LEARNING=1` включает самообучение ядра: ответ собеседника на её первое сообщение (быстрый и тёплый или раздражённый, молчание 12 часов) — награда, ночью ядро само усыпляет её с этой наградой, и желание писать первой постепенно подстраивается. Сон за ночь один: бот не запускает свой ежедневный сон, а дневник снов берёт отчёт ночи из ядра. Бесплатным собеседникам ядро сердцебиение не ведёт, их сон по-прежнему консолидируется в момент рассказа. `/proactive_check` показывает множитель и последний исход.

Весь доступ к мозгу — через `brain_backend.py` (`LocalBrain`, `CloudBrain`); модули бота не обращаются к внутренностям движка. Если облако не отвечает, бот отвечает без блока состояния и пишет ошибку в лог.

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
