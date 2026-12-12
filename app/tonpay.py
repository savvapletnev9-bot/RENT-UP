"""Проверка оплаты в TON через публичный API toncenter.

Как это работает: покупатель переводит TON на наш кошелёк и в комментарии
пишет номер заказа (например RU-482913). Мы читаем входящие переводы нашего
кошелька и ищем перевод с таким комментарием и нужной суммой.
Одна транзакция может оплатить только один заказ (хеш сохраняется в базе).
"""
import base64
from dataclasses import dataclass
from urllib.parse import quote


@dataclass
class IncomingTransfer:
    tx_hash: str
    lt: int
    sender: str
    amount_nano: int
    comment: str
    utime: int


def _comment_from_msg(msg: dict) -> str:
    text = msg.get("message") or ""
    if text:
        return text.strip()
    data = msg.get("msg_data") or {}
    if data.get("@type") == "msg.dataText" and data.get("text"):
        try:
            return base64.b64decode(data["text"]).decode("utf-8", "ignore").strip()
        except Exception:
            return ""
    return ""


def parse_transactions(result: list) -> list[IncomingTransfer]:
    """Разбирает ответ toncenter /getTransactions. Берём только входящие переводы
    от внешних отправителей (у которых есть source и value > 0)."""
    out = []
    for tx in result or []:
        msg = tx.get("in_msg") or {}
        src = msg.get("source") or ""
        try:
            value = int(msg.get("value") or 0)
        except (TypeError, ValueError):
            value = 0
        if not src or value <= 0:
            continue
        tid = tx.get("transaction_id") or {}
        out.append(
            IncomingTransfer(
                tx_hash=tid.get("hash", ""),
                lt=int(tid.get("lt", 0) or 0),
                sender=src,
                amount_nano=value,
                comment=_comment_from_msg(msg),
                utime=int(tx.get("utime", 0) or 0),
            )
        )
    return out


def normalize_code(text: str) -> str:
    return (text or "").strip().upper().replace(" ", "")


def match_payment(transfers: list[IncomingTransfer], code: str, amount_nano: int, used_hashes: set[str],
                  not_before: int = 0) -> IncomingTransfer | None:
    """Ищет перевод с комментарием = номер заказа и суммой не меньше нужной."""
    want = normalize_code(code)
    for t in transfers:
        if not t.tx_hash or t.tx_hash in used_hashes:
            continue
        if not_before and t.utime and t.utime < not_before:
            continue
        if normalize_code(t.comment) == want and t.amount_nano >= amount_nano:
            return t
    return None


def payment_links(address: str, amount_nano: int, comment: str) -> dict:
    c = quote(comment)
    return {
        "tonkeeper": f"https://app.tonkeeper.com/transfer/{address}?amount={amount_nano}&text={c}",
        "ton": f"ton://transfer/{address}?amount={amount_nano}&text={c}",
    }


async def fetch_incoming(client, base_url: str, address: str, api_key: str = "", limit: int = 50) -> list[IncomingTransfer]:
    params = {"address": address, "limit": limit, "archival": "true"}
    headers = {"X-API-Key": api_key} if api_key else {}
    r = await client.get(f"{base_url}/getTransactions", params=params, headers=headers, timeout=20)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"toncenter: {data.get('error')}")
    return parse_transactions(data.get("result", []))
