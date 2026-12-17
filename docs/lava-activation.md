# Активация Kristina Affection Pro через Lava.top

После первой подтверждённой покупки письмо уходит на email из уведомления Lava.top. Покупатель открывает ссылку в нужном аккаунте Telegram и нажимает «Запустить». При продлении уже привязанного аккаунта повторная активация не нужна.

## Перед включением

1. Сверьте ID продукта и предложения в кабинете Lava.top с `LAVA_AFFECTION_IDS` в [.env.example](../.env.example). Значения по умолчанию взяты из ссылок на [сайте](../site/index.html). В переменной перечисляются допустимые ID через запятую. Не добавляйте туда другие продукты. Уведомления с незнакомыми ID получают ответ `ignored`.
2. Проверьте подписку на события `payment.success` и `subscription.recurring.payment.success` по HTTPS на `/webhook/lava`. Ключ заголовка `X-Api-Key` должен совпадать с `LAVA_WEBHOOK_SECRET`. См. [инструкцию Lava.top](https://developers.lava.top/ru). Требуются ID контракта и email покупателя. Редирект из браузера не даёт права на Pro.
3. Убедитесь, что приёмник и бот используют одну базу `KRISTINA_ENTITLEMENTS_DB` и что `COMPANION_BOT_USERNAME=kristinaffection_bot`. Замените старую заглушку `your_companion_bot`, если она осталась.

### Настройка Gmail на kristina-prod

Войдите в аккаунт `aiagent2046@gmail.com` с двухэтапной аутентификацией. Создайте [пароль приложения Google](https://myaccount.google.com/apppasswords) для Kristina Affection. Из проверенной копии проекта на ноутбуке запустите `bash deploy/setup-gmail.sh`. Когда появится запрос Google app password, введите полученный пароль. Ввод скрыт. Пароль не передаётся в командной строке.

Скрипт проверяет SMTP с TLS на порту 465 или STARTTLS на 587. После успешного входа он создаёт файл настроек и подключает его к systemd только для приёмника Lava. Существующую конфигурацию скрипт не заменяет. После сообщения `SMTP OK` и `systemd OK` переходите к разделу «Запуск и проверка». Службы продолжают работать без перезапуска, тестовое письмо не отправляется.

### Ручная настройка для другого SMTP-сервера

Подготовьте проверенный адрес отправителя и отдельный SMTP-пароль. Для systemd сохраните их на сервере в закрытом файле `/etc/kristina-activation.env` с владельцем root и правами 0600. Пример с вымышленными значениями приведён ниже. 465 использует TLS с момента подключения, 587 требует STARTTLS. Открытая передача пароля не поддерживается.

```dotenv
ACTIVATION_SMTP_HOST=smtp.example.org
ACTIVATION_SMTP_PORT=465
ACTIVATION_SMTP_FROM=pro@example.org
ACTIVATION_SMTP_USER=pro@example.org
ACTIVATION_SMTP_PASSWORD='replace-with-smtp-password'
```

Выполните `sudo systemctl edit kristina-lava-webhook` и добавьте в настройки сервиса две строки.

```ini
[Service]
EnvironmentFile=/etc/kristina-activation.env
```

## Запуск и проверка

Обновите код в /opt/kristina-companion-bot, включая activation_mail.py, kristina_sfw_billing.py и lava_webhook_server.py. При запуске таблица очереди добавится к уже существующей базе. Для применения изменённого обработчика активации перезапустите и бота.

```bash
sudo systemctl daemon-reload
sudo systemctl restart kristina-lava-webhook kristina-companion
sudo systemctl is-active kristina-lava-webhook kristina-companion
sudo journalctl -u kristina-lava-webhook --since "10 min ago" --no-pager | grep -E 'Activation|Processed B2C|unrecognised'
```

Ожидайте `Activation mail worker started`. Строка `Activation delivery paused` означает ошибку конфигурации. Проверьте переменные и перезапустите приёмник. Платежи сохраняются в очереди даже при выключенной почте. Ответ /health проверяет только доступность HTTP-сервера.

Для проверки без списания запустите тесты в окружении разработки.

```bash
python -m pytest -q tests/test_activation*.py tests/test_billing.py tests/test_lava_alert_isolation.py
```

При следующей подтверждённой продаже проверьте `result=created`, затем `Activation SMTP accepted`, получение письма и статус Pro после нажатия «Запустить». SMTP подтверждает приём письма почтовым сервером. Попадание во входящие нужно проверять отдельно.

## Восстановление

При ошибке отправка повторится через минуту, затем через две, четыре и далее с интервалом до часа. После аварии при отправке очередь вернётся к задаче через пять минут. Если SMTP уже принял письмо до аварии, возможен дубль с той же одноразовой ссылкой. Отменённые, истёкшие и активированные подписки пропускаются.

Для диагностики выполните запрос в базе подписок. Сопоставьте внутренний ID с подтверждённой продажей в закрытой админской сессии. Не публикуйте email и токены.

```sql
SELECT s.id, s.updated_at, s.status, s.token_redeemed, q.attempts,
       datetime(q.sent_at,'unixepoch') AS smtp_utc, q.last_error
FROM subscriptions s LEFT JOIN activation_outbox q ON q.subscription_id=s.id
WHERE s.provider='lava.top' ORDER BY s.id DESC LIMIT 20;
```

Для повторной отправки укажите внутренний ID подписки вместо 123 и фактический путь к базе. Для старых заказов сначала проверьте продукт и успешную оплату в кабинете. Автоматической рассылки по старой базе нет.

```bash
cd /opt/kristina-companion-bot
sudo -u kristina venv/bin/python activation_mail.py --db data/companion_entitlements.db --retry 123
```

Команда ставит в очередь прежнюю ссылку только на исходный адрес покупателя. Она не продлевает доступ и не проводит оплату.
