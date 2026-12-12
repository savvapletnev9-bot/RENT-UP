"""Основная логика: каталог, бронь, оплата, сроки аренды."""
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from . import config, pricing, tonconnect, tonpay
from .db import (AuditLog, Lot, NftItem, Notification, Order, Payment, Session, TcSession, User, now)

log = logging.getLogger("rentup")

HOLDING = ("paid", "active", "ended")   # заказы, которые держат лот занятым


def as_utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- стартовый каталог ----------

async def seed_catalog():
    """Заносит стартовый каталог, если база пустая. Повторно ничего не дублирует."""
    async with Session() as s:
        if (await s.scalar(select(func.count(Lot.id)))):
            return
        data = json.loads((Path(__file__).parent / "seed_data.json").read_text("utf-8"))
        lots = {}
        for key, meta in data["sets"].items():
            until = meta.get("until")
            group = [i for i in data["items"] if i["set"] == key]
            names = [i["col"] for i in group if i.get("col")]
            head = names[0] if names else "NFT"
            title = f"{head} и ещё {len(group) - 1} NFT" if len(group) > 1 else head
            lot = Lot(key=key, kind="nft", title=title, price_ton=meta["price"],
                      manual_busy=(until == "busy"),
                      busy_until=datetime.fromisoformat(until).replace(tzinfo=timezone(timedelta(hours=10)))
                      if until and until != "busy" else None)
            s.add(lot)
            lots[key] = lot
        await s.flush()
        for it in data["items"]:
            s.add(NftItem(lot_id=lots[it["set"]].id, collection=it.get("col"), number=it.get("num") or None,
                          backdrop=it.get("bg"), img=it["img"].split("/")[-1]))
        for u in data["users"]:
            until = u.get("until")
            s.add(Lot(key="u:" + u["name"], kind="user", title="@" + u["name"],
                      price_ton=pricing.username_price(u["name"]),
                      busy_until=datetime.fromisoformat(until).replace(tzinfo=timezone(timedelta(hours=10)))
                      if until else None))
        await s.commit()
        log.info("стартовый каталог загружен")


# ---------- занятость ----------

async def busy_lot_ids(s) -> set[int]:
    t = now()
    q = select(Order.lot_id).where(
        (Order.status.in_(HOLDING)) | ((Order.status == "reserved") & (Order.reserve_until > t)))
    ids = set((await s.scalars(q)).all())
    for lot in (await s.scalars(select(Lot))).all():
        bu = as_utc(lot.busy_until)
        if lot.manual_busy or (bu and bu > t):
            ids.add(lot.id)
    return ids


async def catalog() -> dict:
    data = json.loads((Path(__file__).parent / "seed_data.json").read_text("utf-8"))
    async with Session() as s:
        busy = await busy_lot_ids(s)
        lots = (await s.scalars(select(Lot).where(Lot.hidden.is_(False)))).all()
        items = (await s.scalars(select(NftItem))).all()
    by_id = {l.id: l for l in lots}
    sets, users = {}, []
    for l in lots:
        if l.kind == "nft":
            sets[l.key] = {"price": l.price_ton, "n": 0, "busy": l.id in busy, "min": l.min_days, "max": l.max_days}
        else:
            users.append({"id": l.id, "key": l.key, "name": l.key[2:], "price": l.price_ton,
                          "busy": l.id in busy, "min": l.min_days, "max": l.max_days})
    out_items = []
    for it in items:
        l = by_id.get(it.lot_id)
        if not l:
            continue
        sets[l.key]["n"] += 1
        out_items.append({"img": "nft/" + it.img, "col": it.collection, "bg": it.backdrop, "set": l.key})
    return {"colors": data["colors"], "sets": sets, "items": out_items, "users": users}


# ---------- пользователи ----------

async def upsert_user(tg_user: dict) -> User:
    async with Session() as s:
        u = await s.get(User, int(tg_user["id"]))
        if not u:
            u = User(tg_id=int(tg_user["id"]))
            s.add(u)
        u.username = tg_user.get("username")
        u.first_name = tg_user.get("first_name")
        await s.commit()
        return u


# ---------- заказы ----------

class OrderError(Exception):
    pass


def new_code() -> str:
    return "RU-" + "".join(secrets.choice("0123456789") for _ in range(6))


async def create_order(user_id: int, lot_key: str, days: int) -> Order:
    async with Session() as s:
        user = await s.get(User, user_id)
        if user and user.blocked:
            raise OrderError("Ваш аккаунт заблокирован. Напишите в поддержку.")
        lot = await s.scalar(select(Lot).where(Lot.key == lot_key).with_for_update())
        if not lot or lot.hidden:
            raise OrderError("Товар не найден")
        if not (lot.min_days <= days <= lot.max_days):
            raise OrderError(f"Срок аренды: от {lot.min_days} до {lot.max_days} суток")
        # одна активная бронь на пользователя — защита от повторных заказов
        mine = await s.scalar(select(Order).where(Order.user_id == user_id, Order.status == "reserved",
                                                  Order.reserve_until > now()))
        if mine:
            if mine.lot_id == lot.id:
                return mine
            raise OrderError(f"У вас уже есть неоплаченный заказ {mine.code}. Оплатите или дождитесь отмены брони.")
        # повторная проверка доступности прямо перед бронью
        if lot.id in await busy_lot_ids(s):
            raise OrderError("Этот товар уже занят. Выберите другой.")
        for _ in range(5):
            code = new_code()
            if not await s.scalar(select(Order.id).where(Order.code == code)):
                break
        order = Order(code=code, user_id=user_id, lot_id=lot.id, days=days,
                      amount_nano=pricing.rental_total_nano(lot.price_ton, days),
                      reserve_until=now() + timedelta(minutes=config.RESERVE_MINUTES))
        s.add(order)
        await s.commit()
        return order


async def order_view(order: Order, lot: Lot | None = None) -> dict:
    if lot is None:
        async with Session() as s:
            lot = await s.get(Lot, order.lot_id)
    d = {
        "code": order.code, "status": order.status, "days": order.days,
        "amount": pricing.nano_to_ton(order.amount_nano), "amount_nano": order.amount_nano,
        "lot": lot.key if lot else None, "title": lot.title if lot else "",
        "kind": lot.kind if lot else None,
        "reserve_until": as_utc(order.reserve_until).isoformat(),
        "starts_at": as_utc(order.starts_at).isoformat() if order.starts_at else None,
        "ends_at": as_utc(order.ends_at).isoformat() if order.ends_at else None,
        "address": config.TON_WALLET, "network": config.TON_NETWORK,
    }
    if order.status == "reserved" and config.TON_WALLET:
        d["links"] = tonpay.payment_links(config.TON_WALLET, order.amount_nano, order.code)
    return d


async def user_orders(user_id: int) -> list[dict]:
    async with Session() as s:
        rows = (await s.execute(select(Order, Lot).join(Lot, Lot.id == Order.lot_id)
                                .where(Order.user_id == user_id).order_by(Order.id.desc()).limit(50))).all()
    return [await order_view(o, l) for o, l in rows]


# ---------- проверка оплат ----------

async def check_payments(notify=None) -> int:
    """Ищет оплаты для всех неоплаченных заказов. Возвращает число найденных."""
    if not config.TON_WALLET:
        return 0
    async with Session() as s:
        pending = (await s.scalars(select(Order).where(Order.status == "reserved"))).all()
        if not pending:
            return 0
        used = set((await s.scalars(select(Payment.tx_hash))).all())
    try:
        async with httpx.AsyncClient() as client:
            transfers = await tonpay.fetch_incoming(client, config.TONCENTER_URL, config.TON_WALLET,
                                                    config.TONCENTER_KEY)
    except Exception as e:  # сеть или лимиты toncenter
        log.warning("не удалось получить транзакции: %s", e)
        return 0
    found = 0
    for o in pending:
        t = tonpay.match_payment(transfers, o.code, o.amount_nano, used,
                                 not_before=int(as_utc(o.created_at).timestamp()) - 60)
        if not t:
            continue
        async with Session() as s:
            order = await s.get(Order, o.id)
            if order.status != "reserved":
                continue
            s.add(Payment(order_id=order.id, tx_hash=t.tx_hash, sender=t.sender, amount_nano=t.amount_nano))
            order.status = "paid"
            order.paid_at = now()
            lot = await s.get(Lot, order.lot_id)
            auto = is_auto(lot)
            if auto:  # автоаренда: сразу активна, срок идёт с момента оплаты
                order.status = "active"
                order.starts_at = order.paid_at
                order.ends_at = order.paid_at + timedelta(days=order.days)
            try:
                await s.commit()
            except IntegrityError:  # эта транзакция уже засчитана
                await s.rollback()
                continue
        used.add(t.tx_hash)
        found += 1
        log.info("оплачен заказ %s (%s)", o.code, t.tx_hash)
        if notify:
            await notify("paid_auto" if auto else "paid", o.id)
    return found


# ---------- сроки ----------

async def tick(notify=None):
    """Фоновая проверка раз в ~30 секунд."""
    t = now()
    async with Session() as s:
        expired = (await s.scalars(select(Order).where(Order.status == "reserved",
                                                        Order.reserve_until <= t))).all()
        ids_exp = [o.id for o in expired]
        if ids_exp:
            await s.execute(update(Order).where(Order.id.in_(ids_exp)).values(status="expired"))
        soon = (await s.scalars(select(Order).where(Order.status == "active", Order.reminded.is_(False),
                                                     Order.ends_at <= t + timedelta(hours=6)))).all()
        ids_soon = [o.id for o in soon if as_utc(o.ends_at) > t]
        if ids_soon:
            await s.execute(update(Order).where(Order.id.in_(ids_soon)).values(reminded=True))
        ended = (await s.scalars(select(Order).where(Order.status == "active", Order.ends_at <= t))).all()
        ids_end = [o.id for o in ended]
        if ids_end:
            await s.execute(update(Order).where(Order.id.in_(ids_end)).values(status="ended"))
        await s.commit()
    # автоаренда: по окончании срока бот сам отключает кошелёк от Fragment арендатора
    ids_auto_closed = []
    for oid in ids_end:
        async with Session() as s:
            o = await s.get(Order, oid)
            lot = await s.get(Lot, o.lot_id)
        if config.AUTO_LOT and lot.key == config.AUTO_LOT:
            try:
                await disconnect_order(oid)
                async with Session() as s:
                    o = await s.get(Order, oid)
                    o.status = "closed"
                    s.add(AuditLog(admin_id=0, action="auto_disconnect", details=o.code))
                    await s.commit()
                ids_auto_closed.append(oid)
            except Exception:
                log.exception("не удалось отключить %s", oid)
    ids_end = [i for i in ids_end if i not in ids_auto_closed]
    await check_payments(notify)
    if notify:
        for i in ids_exp:
            await notify("expired", i)
        for i in ids_soon:
            await notify("soon", i)
        for i in ids_end:
            await notify("ended", i)
        for i in ids_auto_closed:
            await notify("auto_ended", i)


async def once(key: str) -> bool:
    """True, если уведомление с таким ключом ещё не отправляли (защита от дублей)."""
    async with Session() as s:
        s.add(Notification(key=key))
        try:
            await s.commit()
            return True
        except IntegrityError:
            await s.rollback()
            return False


async def admin_set_status(admin_id: int, order_id: int, action: str) -> Order | None:
    async with Session() as s:
        o = await s.get(Order, order_id)
        if not o:
            return None
        if action == "deliver" and o.status == "paid":
            o.status = "active"
            o.starts_at = now()
            o.ends_at = o.starts_at + timedelta(days=o.days)
        elif action == "close" and o.status in ("active", "ended"):
            o.status = "closed"
        elif action == "cancel" and o.status in ("reserved", "paid"):
            o.status = "cancelled"
        else:
            return None
        s.add(AuditLog(admin_id=admin_id, action=f"order_{action}", details=o.code))
        await s.commit()
        return o


# ---------- автоаренда через Fragment ----------

def is_auto(lot) -> bool:
    w = tonconnect.wallet()
    return bool(lot and config.AUTO_LOT and lot.key == config.AUTO_LOT and w and w.ok)


async def active_auto_order(user_id: int):
    async with Session() as s:
        return (await s.execute(select(Order, Lot).join(Lot, Lot.id == Order.lot_id).where(
            Order.user_id == user_id, Order.status == "active", Lot.key == config.AUTO_LOT,
            Order.ends_at > now()).order_by(Order.id.desc()))).first()


async def connect_for_order(order: Order, req: "tonconnect.ConnectRequest"):
    w = tonconnect.wallet()
    if not (w and w.ok):
        raise tonconnect.TcError("Автоподключение временно недоступно. Напишите /support.")
    await disconnect_order(order.id)          # старое подключение этого заказа — закрываем
    sk = tonconnect.new_session_key()
    event_id = int(time.time() * 1000)
    await tonconnect.bridge_send(sk, req.client_id, w.connect_event(req, event_id))
    async with Session() as s:
        s.add(TcSession(order_id=order.id, client_id=req.client_id, session_sk=sk, event_id=event_id))
        await s.commit()


async def disconnect_order(order_id: int):
    async with Session() as s:
        sessions = (await s.scalars(select(TcSession).where(TcSession.order_id == order_id,
                                                            TcSession.disconnected_at.is_(None)))).all()
    for ts in sessions:
        try:
            await tonconnect.bridge_send(ts.session_sk, ts.client_id,
                                         {"event": "disconnect", "id": ts.event_id + 1, "payload": {}})
        except Exception as e:
            log.warning("disconnect %s: %s", ts.id, e)
        async with Session() as s:
            x = await s.get(TcSession, ts.id)
            x.disconnected_at = now()
            await s.commit()
