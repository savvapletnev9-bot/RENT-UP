import hashlib
import hmac
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app import pricing, tonpay  # noqa: E402
from app.tgauth import InitDataError, verify_init_data  # noqa: E402

TOKEN = "123456:TEST-token"


def make_init(user: dict, token=TOKEN, auth_date=None):
    data = {"auth_date": str(auth_date or int(time.time())), "query_id": "AAA", "user": json.dumps(user)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def test_init_data_ok():
    u = verify_init_data(make_init({"id": 42, "first_name": "Савва"}), TOKEN)
    assert u["id"] == 42


def test_init_data_forged():
    with pytest.raises(InitDataError):
        verify_init_data(make_init({"id": 42}, token="999:other"), TOKEN)


def test_init_data_old():
    with pytest.raises(InitDataError):
        verify_init_data(make_init({"id": 42}, auth_date=1000), TOKEN)


def test_prices():
    assert pricing.username_price("uoffx") == 0.5
    assert pricing.username_price("terhup") == 0.4
    assert pricing.username_price("pozwonit") == 0.3
    assert pricing.username_price("nepokorumuy") == 0.2
    assert pricing.rental_total_nano(0.3, 3) == 900_000_000
    assert pricing.rental_total_nano(0.2, 1) == 200_000_000
    assert pricing.nano_to_ton(900_000_000) == "0.9"
    with pytest.raises(ValueError):
        pricing.rental_total_nano(0.2, 0)


def tx(h, value, comment, src="EQsender", utime=2_000_000_000):
    return {"transaction_id": {"hash": h, "lt": "1"}, "utime": utime,
            "in_msg": {"source": src, "value": str(value), "message": comment}}


def test_payment_match():
    transfers = tonpay.parse_transactions([
        tx("h1", 100_000_000, "RU-111111"),           # мало денег
        tx("h2", 900_000_000, "ru-222222 "),          # верный, регистр/пробел не важны
        tx("h3", 900_000_000, "RU-333333", src=""),   # исходящий — пропускаем
    ])
    assert len(transfers) == 2
    assert tonpay.match_payment(transfers, "RU-111111", 200_000_000, set()) is None
    m = tonpay.match_payment(transfers, "RU-222222", 900_000_000, set())
    assert m and m.tx_hash == "h2"
    # одна транзакция не может оплатить заказ повторно
    assert tonpay.match_payment(transfers, "RU-222222", 900_000_000, {"h2"}) is None


def test_payment_before_order_ignored():
    transfers = tonpay.parse_transactions([tx("h9", 900_000_000, "RU-999999", utime=100)])
    assert tonpay.match_payment(transfers, "RU-999999", 900_000_000, set(), not_before=200) is None
