"""Проверка подписи Telegram initData (данные пользователя из Mini App).

Без этой проверки любой мог бы выдать себя за другого пользователя.
Документация: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
"""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


class InitDataError(Exception):
    pass


def verify_init_data(init_data: str, bot_token: str, max_age: int = 24 * 3600) -> dict:
    """Возвращает данные пользователя или бросает InitDataError."""
    if not init_data or not bot_token:
        raise InitDataError("нет данных авторизации")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise InitDataError("нет подписи")
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        raise InitDataError("неверная подпись")
    auth_date = int(pairs.get("auth_date", "0") or 0)
    if max_age and time.time() - auth_date > max_age:
        raise InitDataError("данные устарели, откройте приложение заново")
    try:
        user = json.loads(pairs.get("user", "{}"))
    except json.JSONDecodeError as e:
        raise InitDataError("повреждённые данные") from e
    if not isinstance(user, dict) or not user.get("id"):
        raise InitDataError("нет пользователя")
    return user
