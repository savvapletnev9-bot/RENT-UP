"""Настройки RENT UP. Все секреты берутся только из переменных окружения."""
import os


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")
ADMIN_ID = int(_env("ADMIN_TELEGRAM_ID", "0") or 0)

# Адрес сайта. На Render он подставляется сам (RENDER_EXTERNAL_URL).
PUBLIC_URL = (_env("PUBLIC_URL") or _env("RENDER_EXTERNAL_URL")).rstrip("/")

# Секрет для вебхука Telegram (любая длинная случайная строка).
# Telegram разрешает в секрете только A-Z a-z 0-9 _ -, поэтому превращаем
# любую строку в безопасный hex-хеш.
import hashlib as _hashlib
WEBHOOK_SECRET = _hashlib.sha256(
    (_env("WEBHOOK_SECRET") or BOT_TOKEN or "rentup").encode()).hexdigest()

# База данных. Render отдаёт адрес вида postgresql://...
_db = _env("DATABASE_URL", "sqlite+aiosqlite:///./rentup.db")
if _db.startswith("postgres://"):
    _db = "postgresql://" + _db[len("postgres://"):]
if _db.startswith("postgresql://"):
    _db = "postgresql+asyncpg://" + _db[len("postgresql://"):]
DATABASE_URL = _db

# TON
TON_WALLET = _env("TON_WALLET_ADDRESS")          # куда приходят оплаты
TON_NETWORK = _env("TON_NETWORK", "testnet")     # testnet или mainnet
TONCENTER_KEY = _env("TONCENTER_API_KEY")
TONCENTER_URL = (
    "https://toncenter.com/api/v2" if TON_NETWORK == "mainnet" else "https://testnet.toncenter.com/api/v2"
)

RESERVE_MINUTES = int(_env("RESERVE_MINUTES", "15"))
MIN_DAYS = 1
MAX_DAYS = 30
SUPPORT_CONTACT = _env("SUPPORT_CONTACT", "@solo_last")

# Автоаренда юзернейма через Fragment (тестовый лот).
# AUTO_LOT — ключ лота, например u:terhup; кошелёк W5, где лежит только этот юзернейм.
AUTO_LOT = _env("AUTO_LOT")
AUTO_WALLET_ADDRESS = _env("AUTO_WALLET_ADDRESS")
AUTO_WALLET_MNEMONIC = _env("AUTO_WALLET_MNEMONIC")   # 24 слова — ТОЛЬКО в Render, не в коде
