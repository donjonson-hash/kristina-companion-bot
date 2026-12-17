#!/usr/bin/env bash
# Run on the laptop. Only the program travels in the SSH command line.
# Install the provider key on the webhook service only, never in the shared .env.
set -euo pipefail
program=$(python3 -I -c 'import sys, shlex; print(shlex.quote(sys.stdin.read()))' <<'PY'
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import time
import warnings
from decimal import Decimal, InvalidOperation
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

service = "kristina-lava-webhook.service"
app = Path("/opt/kristina-companion-bot")
env = Path("/etc/kristina-lava-checkout.env")
drop = Path("/etc/systemd/system") / (service + ".d") / "95-lava-checkout.conf"


def ctl(*args):
    return subprocess.check_output(
        ["systemctl", *args], text=True, timeout=60, stderr=subprocess.DEVNULL
    ).strip()


def running_env():
    pid = int(ctl("show", service, "-p", "MainPID", "--value"))
    if pid <= 0:
        raise RuntimeError("Service is not running")
    items = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    return dict(item.split(b"=", 1) for item in items if b"=" in item)


def verify(expected):
    # Never follow redirects or forward data through a proxy.
    for _ in range(20):
        conn = HTTPConnection("127.0.0.1", 8091, timeout=2)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            status = json.loads(response.read(4096))
            if (response.status == 200 and isinstance(status, dict)
                    and status.get("ok") is True
                    and status.get("service") == "kristina-lava-webhook"
                    and (not expected or status.get("checkout_ready") is True)
                    and running_env().get(b"LAVA_API_KEY", b"") == expected):
                return
        except (OSError, ValueError, HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(1)
    raise RuntimeError("Webhook health check failed")


def monthly_price(price):
    if (not isinstance(price, dict) or price.get("periodicity") != "MONTHLY"
            or price.get("currency") not in ("RUB", "EUR", "USD")):
        return False
    try:
        amount = Decimal(str(price.get("amount")))
        return amount.is_finite() and amount > 0
    except InvalidOperation:
        return False


def check_catalog(key):
    # Read only the deployed literal IDs. Never import the app under sudo.
    source = (app / "lava_checkout.py").read_text(encoding="utf-8")
    ids = dict(re.findall(r'^((?:PRODUCT|OFFER)_ID) = "([0-9a-f-]{36})"$', source, re.M))
    if len(ids) != 2:
        sys.exit("Не удалось прочитать PRODUCT_ID и OFFER_ID. Файлы не изменены.")
    host = "gate.lava.top"
    path = "/api/v2/products"
    params = dict(productTypes="SUBSCRIPTION", feedVisibility="ALL", showAllSubscriptionPeriods="true")
    headers = {"X-Api-Key": key, "Accept": "application/json"}
    seen = set()
    total = 0
    for number in range(1, 11):
        conn = HTTPSConnection(host, timeout=12)
        try:
            conn.request("GET", path + "?" + urlencode(params), headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                sys.exit(f"Каталог Lava.top вернул HTTP {response.status}. Проверьте API-ключ и доступ. Файлы не изменены.")
            limit = 4 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError
            page = json.loads(body)
        finally:
            conn.close()
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise ValueError
        total += len(page["items"])
        for item in page["items"]:
            if not isinstance(item, dict):
                continue
            # Live v2 catalogs can return the subscription directly. The Swagger
            # example instead wraps a product in {"type": "PRODUCT", "data": ...}.
            if "data" in item:
                if item.get("type") != "PRODUCT":
                    continue
                product = item["data"]
            else:
                product = item
            if (not isinstance(product, dict) or product.get("id") != ids["PRODUCT_ID"]
                    or product.get("type") != "SUBSCRIPTION"):
                continue
            for offer in product.get("offers") or []:
                if not isinstance(offer, dict) or offer.get("id") != ids["OFFER_ID"]:
                    continue
                currencies = sorted({p["currency"] for p in offer.get("prices") or [] if monthly_price(p)})
                if currencies:
                    form = "flat" if product is item else "data"
                    print(f"CATALOG OK | page={number} | format={form} | product+offer OK | MONTHLY {','.join(currencies)}")
                    return
                sys.exit("У тарифа Kristina нет месячной цены в RUB, EUR или USD. Файлы не изменены.")
        # Never request nextPage directly or forward the key to a redirect.
        link = page.get("nextPage")
        if not link:
            break
        if not isinstance(link, str):
            raise ValueError
        url = urlsplit(link)
        if (url.scheme, url.netloc, url.path) != ("https", host, path):
            raise ValueError
        cursors = parse_qs(url.query, keep_blank_values=True).get("beforeCreatedAt", [])
        if len(cursors) != 1 or not cursors[0] or len(cursors[0]) > 128 or cursors[0] in seen:
            raise ValueError
        params["beforeCreatedAt"] = cursors[0]
        seen.add(cursors[0])
    sys.exit(f"Тариф Kristina не найден. Проверено страниц {number}, записей {total}. Проверьте ключ и ID. Файлы не изменены.")


def interrupted(*_):
    raise KeyboardInterrupt


def main():
    if not sys.stdin.isatty() or os.geteuid() != 0:
        sys.exit("Требуется интерактивный сеанс sudo.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    if not (app / "lava_checkout.py").is_file():
        sys.exit("Сначала установите на сервер версию с lava_checkout.py.")
    if drop.parent.is_symlink() or any(p.exists() or p.is_symlink() for p in (env, drop)):
        sys.exit("Проверьте существующую конфигурацию. Файлы не изменены.")
    ctl("is-active", service)
    current = running_env()
    if current.get(b"LAVA_API_KEY"):
        sys.exit("Сервис уже использует LAVA_API_KEY. Файлы не изменены.")
    if not current.get(b"LAVA_WEBHOOK_SECRET"):
        sys.exit("Не найден LAVA_WEBHOOK_SECRET у работающего сервиса.")
    key = getpass.getpass("Lava.top API key (hidden, NOT the webhook secret): ")
    if (not key or not key.isascii() or not key.isprintable()
            or any(c in key for c in " '*") or key.encode() == current[b"LAVA_WEBHOOK_SECRET"]):
        sys.exit("Нужен полный API-ключ Lava.top, отличный от секрета вебхука.")
    print("Сначала скрипт проверит ежемесячный тариф через GET каталога Lava.top без создания счёта.")
    try:
        check_catalog(key)
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        sys.exit("Не удалось проверить каталог Lava.top. Файлы не изменены.")
    if input("Для установки ключа и перезапуска kristina-lava-webhook введите CHECKOUT: ") != "CHECKOUT":
        sys.exit("Файлы не изменены.")

    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupted)
    created = []
    restart_attempted = False
    try:
        drop.parent.mkdir(mode=0o755, exist_ok=True)
        for path, content in (
            (env, f"LAVA_API_KEY='{key}'\n"),
            (drop, f"[Service]\nEnvironmentFile={env}\n"),
        ):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created.append(path)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                os.fchown(fd, 0, 0)
                os.fchmod(fd, 0o600)
                out.write(content)
                out.flush()
                os.fsync(fd)
        ctl("daemon-reload")
        restart_attempted = True
        ctl("restart", service)
        verify(key.encode())
    except BaseException:
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)
        for path in reversed(created):
            path.unlink(missing_ok=True)
        if created:
            ctl("daemon-reload")
        if restart_attempted:
            ctl("restart", service)
            verify(b"")
        sys.exit("Установка отменена. Прежние настройки восстановлены.")
    print("LAVA_API_KEY loaded | health OK | checkout_ready=true | no invoice created")


try:
    main()
except (KeyboardInterrupt, EOFError):
    sys.exit("Ввод прерван.")
except Exception as exc:
    sys.exit(f"Ошибка {type(exc).__name__}. Проверьте состояние сервиса и его конфигурацию.")
PY
)
ssh -t kristina-prod "sudo /usr/bin/python3 -I -c $program" </dev/tty
