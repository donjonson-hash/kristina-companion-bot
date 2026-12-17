"""Offline tests of the installer payload, including the live flat catalog format."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = "10bf0e6d-bf78-47ec-9867-700aab517aee"
OFFER = "40ecb8fb-43d4-4588-b303-a3099b25be34"


@pytest.fixture
def catalog():
    script = (ROOT / "deploy/setup-lava-checkout.sh").read_text()
    payload = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    ns = {"__name__": "test_catalog"}
    exec(compile(payload.split("\ntry:\n    main()")[0], "installer", "exec"), ns)  # noqa: S102 - local installer definitions only
    conn = MagicMock()
    response = conn.return_value.getresponse.return_value
    response.status = 200
    ns.update(app=ROOT, HTTPSConnection=conn)

    def run(*pages):
        response.read.side_effect = [json.dumps(page).encode() for page in pages]
        ns["check_catalog"]("dummy-test-secret")

    return run, conn


def subscription(product=PRODUCT, offer=OFFER, period="MONTHLY"):
    prices = [
        {"amount": "11.00", "currency": currency, "periodicity": period}
        for currency in ("EUR", "USD", "RUB")
    ]
    return {
        "id": product,
        "type": "SUBSCRIPTION",
        "offers": [{"id": offer, "prices": prices}],
    }


@pytest.mark.parametrize("wrapped", [False, True])
def test_monthly_catalog_formats(catalog, capsys, wrapped):
    run, conn = catalog
    row = subscription()
    if wrapped:
        row = {"type": "PRODUCT", "data": row}
    run(
        {
            "items": [],
            "nextPage": "https://gate.lava.top/api/v2/products?beforeCreatedAt=cursor",
        },
        {"items": [row]},
    )
    output = capsys.readouterr().out
    assert "page=2" in output and "MONTHLY EUR,RUB,USD" in output
    assert "dummy-test-secret" not in output
    calls = conn.return_value.request.call_args_list
    assert len(calls) == 2 and all(call.args[0] == "GET" for call in calls)
    assert "beforeCreatedAt=cursor" in calls[1].args[1]


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [subscription(product="other"), subscription(offer="other")],
        [subscription(period="ONE_TIME")],
        [dict(subscription(), type="COURSE")],
        [{"type": "POST", "data": subscription()}],
    ],
)
def test_reject_mismatches(catalog, rows):
    run, _ = catalog
    with pytest.raises(SystemExit) as error:
        run({"items": rows})
    assert "Файлы не изменены" in str(error.value)
    if not rows:
        assert "страниц 1, записей 0" in str(error.value)


def test_reject_offsite_page(catalog):
    run, conn = catalog
    with pytest.raises(ValueError):
        run(
            {
                "items": [],
                "nextPage": "https://example.org/api/v2/products?beforeCreatedAt=cursor",
            }
        )
    conn.assert_called_once_with("gate.lava.top", timeout=12)
