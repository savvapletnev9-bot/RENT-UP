"""Ответ на подключение TON Connect от имени кошелька с арендуемым юзернеймом.

Схема: арендатор на fragment.com жмёт Connect TON → получает ссылку/QR tc://…
→ присылает боту → бот через мост Tonkeeper отправляет Fragment подтверждение
подключения (адрес кошелька + подпись ton_proof).
Когда срок аренды истёк, бот отправляет по тому же мосту событие disconnect.

Бот НЕ принимает и НЕ подписывает транзакции: на запросы Fragment отправить
перевод он просто не отвечает. Подключаться разрешено только к fragment.com.
"""
import base64
import json
import logging
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from . import config, tonwallet

log = logging.getLogger("rentup.tc")

BRIDGE = "https://bridge.tonapi.io/bridge"
ALLOWED_DOMAIN = "fragment.com"


class TcError(Exception):
    pass


@dataclass
class ConnectRequest:
    client_id: str          # публичный ключ сессии Fragment (hex)
    manifest_url: str
    proof_payload: str | None


def parse_link(text: str) -> ConnectRequest:
    text = (text or "").strip()
    i = text.find("tc://")
    if i < 0:
        i = text.find("https://")
    if i < 0:
        raise TcError("Не вижу ссылку. Нужна ссылка, которая начинается с tc://")
    url = text[i:].split()[0]
    q = parse_qs(urlparse(url.replace("tc://", "tc://x/", 1)).query)
    cid = (q.get("id") or [""])[0]
    r = (q.get("r") or [""])[0]
    if len(cid) != 64:
        raise TcError("Ссылка неполная. Скопируйте её целиком кнопкой Copy Link")
    try:
        req = json.loads(r if r.startswith("{") else unquote(r))
    except json.JSONDecodeError:
        raise TcError("Ссылка повреждена. Скопируйте её заново")
    manifest = req.get("manifestUrl", "")
    host = urlparse(manifest).hostname or ""
    if host != ALLOWED_DOMAIN and not host.endswith("." + ALLOWED_DOMAIN):
        raise TcError("Это ссылка не от fragment.com. Подключение разрешено только к Fragment.")
    payload = None
    for it in req.get("items", []):
        if it.get("name") == "ton_proof":
            payload = it.get("payload", "")
    return ConnectRequest(client_id=cid, manifest_url=manifest, proof_payload=payload)


def decode_qr(image_bytes: bytes) -> str:
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise TcError("Не удалось открыть картинку")
    det = cv2.QRCodeDetector()
    for scale in (1.0, 2.0, 0.5):
        im = img if scale == 1.0 else cv2.resize(img, None, fx=scale, fy=scale)
        text, _, _ = det.detectAndDecode(im)
        if text:
            return text
    raise TcError("QR-код не распознан. Пришлите скриншот крупнее или ссылку через Copy Link")


class Wallet:
    """Кошелёк W5, ключи которого заданы 24 словами в переменной окружения."""

    def __init__(self, mnemonic: str, address: str):
        from nacl.signing import SigningKey
        self.words = tonwallet.normalize_mnemonic(mnemonic)
        self.signer = SigningKey(tonwallet.mnemonic_to_seed(self.words))
        self.public_key = bytes(self.signer.verify_key)
        self.friendly = address
        self.wc, self.addr_hash = tonwallet.address_from_friendly(address)
        self.state_init_b64 = ""
        self.ok = False
        self.problem = "проверка ещё не выполнялась"

    async def self_check(self):
        """Проверяет, что 24 слова действительно от этого адреса."""
        try:
            async with httpx.AsyncClient() as c:
                r = await c.get(f"{config.TONCENTER_URL}/getAddressInformation",
                                params={"address": self.friendly}, timeout=20,
                                headers={"X-API-Key": config.TONCENTER_KEY} if config.TONCENTER_KEY else {})
                info = r.json().get("result", {})
            code_b64 = info.get("code") or ""
            if not code_b64:
                self.problem = ("кошелёк ещё не активирован в сети. Отправьте с него любой маленький перевод "
                                "(например 0.01 TON на свой основной кошелёк) и перезапустите проверку")
                return
            code = tonwallet.boc_parse(base64.b64decode(code_b64))
            si = tonwallet.state_init(code, tonwallet.w5_data(self.public_key))
            if si.hash() != self.addr_hash:
                self.problem = ("24 слова не подходят к этому адресу (или кошелёк не W5). "
                                "Проверьте слова и адрес в настройках Render")
                return
            self.state_init_b64 = base64.b64encode(tonwallet.boc_serialize(si)).decode()
            self.ok = True
            self.problem = ""
        except Exception as e:
            log.exception("self-check")
            self.problem = f"ошибка проверки: {e}"

    def connect_event(self, req: ConnectRequest, event_id: int) -> dict:
        items = [{
            "name": "ton_addr",
            "address": tonwallet.raw_address(self.wc, self.addr_hash),
            "network": "-239",
            "publicKey": self.public_key.hex(),
            "walletStateInit": self.state_init_b64,
        }]
        if req.proof_payload is not None:
            ts = int(time.time())
            domain = urlparse(req.manifest_url).hostname
            msg = tonwallet.ton_proof_message(self.wc, self.addr_hash, domain, ts, req.proof_payload)
            sig = self.signer.sign(msg).signature
            items.append({"name": "ton_proof", "proof": {
                "timestamp": ts,
                "domain": {"lengthBytes": len(domain.encode()), "value": domain},
                "signature": base64.b64encode(sig).decode(),
                "payload": req.proof_payload,
                "stateInit": self.state_init_b64,
            }})
        return {"event": "connect", "id": event_id, "payload": {
            "items": items,
            "device": {"platform": "android", "appName": "tonkeeper", "appVersion": "5.0.0",
                       "maxProtocolVersion": 2,
                       "features": ["SendTransaction", {"name": "SendTransaction", "maxMessages": 4}]},
        }}


async def bridge_send(session_sk_hex: str, client_id: str, message: dict):
    from nacl.public import Box, PrivateKey, PublicKey
    sk = PrivateKey(bytes.fromhex(session_sk_hex))
    box = Box(sk, PublicKey(bytes.fromhex(client_id)))
    enc = box.encrypt(json.dumps(message, separators=(",", ":")).encode())
    body = base64.b64encode(bytes(enc)).decode()
    params = {"client_id": bytes(sk.public_key).hex(), "to": client_id, "ttl": "300"}
    async with httpx.AsyncClient() as c:
        r = await c.post(f"{BRIDGE}/message", params=params, content=body, timeout=20)
    if r.status_code >= 300:
        raise TcError(f"мост TON Connect ответил {r.status_code}: {r.text[:200]}")


def new_session_key() -> str:
    from nacl.public import PrivateKey
    return bytes(PrivateKey.generate()).hex()


_wallet: Wallet | None = None


def wallet() -> Wallet | None:
    return _wallet


async def init_wallet():
    global _wallet
    if not (config.AUTO_LOT and config.AUTO_WALLET_MNEMONIC and config.AUTO_WALLET_ADDRESS):
        return
    try:
        _wallet = Wallet(config.AUTO_WALLET_MNEMONIC, config.AUTO_WALLET_ADDRESS)
    except Exception as e:
        log.error("кошелёк автоаренды не загружен: %s", e)
        return
    await _wallet.self_check()
    log.info("кошелёк автоаренды: %s", "OK" if _wallet.ok else _wallet.problem)
