"""Сервер RENT UP: API для Mini App + вебхук бота + раздача самого Mini App."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import bot as tgbot
from . import config, services
from .db import Order, Session, User, init_db
from .tgauth import InitDataError, verify_init_data

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("rentup")


async def background():
    while True:
        try:
            await services.tick(tgbot.notify)
        except Exception:
            log.exception("ошибка фоновой проверки")
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await services.seed_catalog()
    from . import tonconnect
    await tonconnect.init_wallet()
    try:
        await tgbot.setup_webhook()
    except Exception:
        log.exception("не удалось установить вебхук")
    task = asyncio.create_task(background())
    yield
    task.cancel()


app = FastAPI(title="RENT UP", lifespan=lifespan, docs_url=None, redoc_url=None)

# ---- простое ограничение частоты запросов ----
_hits: dict[str, list[float]] = {}


def rate_limit(key: str, limit: int = 30, window: int = 60):
    t = time.time()
    arr = [x for x in _hits.get(key, []) if t - x < window]
    if len(arr) >= limit:
        raise HTTPException(429, "Слишком много запросов, подождите минуту")
    arr.append(t)
    _hits[key] = arr


def current_user(init_data: str | None) -> dict:
    try:
        return verify_init_data(init_data or "", config.BOT_TOKEN)
    except InitDataError as e:
        raise HTTPException(401, f"Откройте приложение через бота: {e}")


@app.post("/tg/webhook")
async def tg_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(None)):
    if x_telegram_bot_api_secret_token != config.WEBHOOK_SECRET:
        raise HTTPException(403)
    data = await request.json()
    update = Update.model_validate(data, context={"bot": tgbot.bot})
    await tgbot.dp.feed_update(tgbot.bot, update)
    return {"ok": True}


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/catalog")
async def api_catalog(request: Request):
    rate_limit("cat:" + (request.client.host if request.client else "?"), 120)
    return await services.catalog()


@app.get("/api/me")
async def api_me(x_init_data: str | None = Header(None)):
    u = current_user(x_init_data)
    await services.upsert_user(u)
    return {"id": u["id"], "first_name": u.get("first_name"), "username": u.get("username"),
            "is_admin": await tgbot.is_admin(int(u["id"]))}


class OrderIn(BaseModel):
    lot: str = Field(min_length=1, max_length=64)
    days: int = Field(ge=1, le=365)


@app.post("/api/orders")
async def api_create_order(body: OrderIn, x_init_data: str | None = Header(None)):
    u = current_user(x_init_data)
    rate_limit(f"ord:{u['id']}", 10)
    await services.upsert_user(u)
    if not config.TON_WALLET:
        raise HTTPException(503, "Оплата ещё не настроена администратором")
    try:
        o = await services.create_order(int(u["id"]), body.lot, body.days)
    except services.OrderError as e:
        raise HTTPException(409, str(e))
    if config.ADMIN_ID and await services.once(f"new:{o.id}"):
        await tgbot.safe_send(config.ADMIN_ID, f"🆕 Новая заявка {o.code} (ждёт оплату)")
    return await services.order_view(o)


@app.get("/api/orders")
async def api_orders(x_init_data: str | None = Header(None)):
    u = current_user(x_init_data)
    return await services.user_orders(int(u["id"]))


@app.post("/api/orders/{code}/check")
async def api_check(code: str, x_init_data: str | None = Header(None)):
    u = current_user(x_init_data)
    rate_limit(f"chk:{u['id']}", 12)
    await services.check_payments(tgbot.notify)
    async with Session() as s:
        o = await s.scalar(select(Order).where(Order.code == code.upper(), Order.user_id == int(u["id"])))
    if not o:
        raise HTTPException(404, "Заказ не найден")
    return await services.order_view(o)


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):
    log.exception("ошибка запроса %s", request.url.path)
    return JSONResponse({"detail": "Внутренняя ошибка, попробуйте ещё раз"}, status_code=500)


# Mini App (папка web) — подключаем последним
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "web", html=True), name="web")
