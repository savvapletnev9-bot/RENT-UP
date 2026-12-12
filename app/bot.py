"""Telegram-бот @RentUpMarketBot (aiogram 3)."""
import html
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           WebAppInfo)
from sqlalchemy import func, select

from . import config, pricing, services, tonconnect
from .db import Admin, Lot, Order, Session, SupportMessage, User

log = logging.getLogger("rentup.bot")

bot = Bot(config.BOT_TOKEN or "0:none", default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
r = Router()
dp.include_router(r)

support_wait: set[int] = set()   # кто сейчас пишет в поддержку


def app_kb(text="Открыть RENT UP"):
    if not config.PUBLIC_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=text, web_app=WebAppInfo(url=config.PUBLIC_URL + "/"))]])


async def is_admin(uid: int) -> bool:
    if uid == config.ADMIN_ID:
        return True
    async with Session() as s:
        return bool(await s.get(Admin, uid))


def esc(t) -> str:
    return html.escape(str(t or ""))


@r.message(CommandStart())
async def start(m: Message):
    await services.upsert_user(m.from_user.model_dump())
    if (m.text or "").endswith("support"):
        return await support(m)
    await m.answer(
        "<b>Добро пожаловать в RENT UP!</b>\n\n"
        "Арендуй Telegram NFT-подарки и юзернеймы в одном месте.\n\n"
        "Открой маркетплейс и выбери то, что тебе нужно 👇",
        reply_markup=app_kb())


@r.message(Command("help"))
async def help_(m: Message):
    await m.answer(
        "<b>Как арендовать</b>\n"
        "1. Откройте RENT UP кнопкой ниже.\n"
        "2. Выберите NFT или юзернейм и срок.\n"
        "3. Оплатите в TON — обязательно с комментарием-номером заказа.\n"
        "4. Бот подтвердит оплату, и мы выдадим аренду.\n\n"
        "/profile — ваш профиль и заказы\n/support — написать в поддержку",
        reply_markup=app_kb())


@r.message(Command("profile"))
async def profile(m: Message):
    async with Session() as s:
        total = await s.scalar(select(func.count(Order.id)).where(Order.user_id == m.from_user.id)) or 0
        active = await s.scalar(select(func.count(Order.id)).where(
            Order.user_id == m.from_user.id, Order.status == "active")) or 0
    un = f"@{esc(m.from_user.username)}" if m.from_user.username else "нет"
    await m.answer(f"<b>Профиль</b>\nИмя: {esc(m.from_user.full_name)}\nUsername: {un}\n"
                   f"ID: <code>{m.from_user.id}</code>\nЗаказов: {total}\nАктивных аренд: {active}",
                   reply_markup=app_kb("Мои аренды"))


@r.message(Command("support"))
async def support(m: Message):
    support_wait.add(m.from_user.id)
    await m.answer("Опишите проблему одним сообщением. Если она связана с заказом — укажите его номер "
                   "(например RU-123456). Администратор ответит здесь же.")


@r.message(Command("admin"))
async def admin_panel(m: Message):
    if not await is_admin(m.from_user.id):
        return await m.answer("Команда недоступна.")
    async with Session() as s:
        rows = (await s.execute(select(Order, Lot).join(Lot, Lot.id == Order.lot_id)
                                .where(Order.status.in_(("paid", "active", "ended")))
                                .order_by(Order.id.desc()).limit(20))).all()
    if not rows:
        return await m.answer("Нет заказов, требующих действий.")
    for o, l in rows:
        await m.answer(order_text(o, l), reply_markup=admin_kb(o))


def order_text(o: Order, l: Lot, user: User | None = None) -> str:
    st = {"paid": "💰 Оплачен — нужно выдать", "active": "✅ Аренда идёт", "ended": "⏰ Срок вышел — забрать",
          "reserved": "⏳ Ждёт оплату", "closed": "Закрыт", "expired": "Бронь истекла", "cancelled": "Отменён"}
    who = ""
    if user:
        who = f"\nКлиент: {('@' + esc(user.username)) if user.username else esc(user.first_name)} (ID <code>{user.tg_id}</code>)"
    end = f"\nДо: {services.as_utc(o.ends_at):%d.%m %H:%M} UTC" if o.ends_at else ""
    return (f"<b>Заказ {o.code}</b> — {st.get(o.status, o.status)}\n{esc(l.title)}, {o.days} сут., "
            f"{pricing.nano_to_ton(o.amount_nano)} TON{who}{end}")


def admin_kb(o: Order):
    btn = []
    if o.status == "paid":
        btn = [InlineKeyboardButton(text="✅ Выдал", callback_data=f"adm:deliver:{o.id}"),
               InlineKeyboardButton(text="✖ Отменить", callback_data=f"adm:cancel:{o.id}")]
    elif o.status in ("active", "ended"):
        btn = [InlineKeyboardButton(text="📦 Забрал, закрыть", callback_data=f"adm:close:{o.id}")]
    return InlineKeyboardMarkup(inline_keyboard=[btn]) if btn else None


def unplug_kb(o: Order):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🔌 Отключить сейчас и закрыть", callback_data=f"unplug:{o.id}")]])


@r.callback_query(F.data.startswith("unplug:"))
async def unplug(c: CallbackQuery):
    if not await is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    oid = int(c.data.split(":")[1])
    await services.disconnect_order(oid)
    o = await services.admin_set_status(c.from_user.id, oid, "close")
    await c.answer("Отключено")
    await c.message.edit_reply_markup(reply_markup=None)
    if o:
        await safe_send(o.user_id, f"Аренда {o.code} завершена администратором. Юзернейм отключён.")


@r.message(Command("autostatus"))
async def autostatus(m: Message):
    if not await is_admin(m.from_user.id):
        return await m.answer("Команда недоступна.")
    w = tonconnect.wallet()
    if not config.AUTO_LOT:
        return await m.answer("Автоаренда выключена: в Render не задан AUTO_LOT.")
    if not w:
        return await m.answer("Кошелёк автоаренды не загружен. Проверьте AUTO_WALLET_MNEMONIC и AUTO_WALLET_ADDRESS в Render.")
    if not w.ok:
        await w.self_check()
    await m.answer(f"Лот: <b>{esc(config.AUTO_LOT)}</b>\nКошелёк: <code>{esc(w.friendly)}</code>\n"
                   + ("✅ Проверка пройдена: 24 слова подходят к адресу, автоподключение работает."
                      if w.ok else f"❌ {esc(w.problem)}"))


async def handle_connect(m: Message, text: str):
    row = await services.active_auto_order(m.from_user.id)
    if not row:
        return await m.answer("У вас нет активной автоаренды. Сначала оплатите юзернейм в RENT UP.", reply_markup=app_kb())
    o, l = row
    try:
        req = tonconnect.parse_link(text)
        await services.connect_for_order(o, req)
    except tonconnect.TcError as e:
        return await m.answer(f"❌ {esc(e)}")
    except Exception:
        log.exception("connect")
        return await m.answer("❌ Не получилось подключиться. Нажмите на Fragment Connect TON ещё раз и пришлите новую ссылку.")
    await m.answer(f"✅ <b>Подключено!</b>\nТеперь на fragment.com: <b>My Assets</b> → {esc(l.title)} → "
                   "<b>Assign to Telegram</b> → выберите свой аккаунт.\n\n"
                   "Если на Fragment кошелёк не появился за минуту — обновите страницу. "
                   "Не помогло — нажмите Connect TON заново и пришлите новую ссылку.")


@r.message(F.text.contains("tc://") | F.text.contains("ton-connect"))
async def tc_text(m: Message):
    await handle_connect(m, m.text)


@r.message(F.photo)
async def tc_photo(m: Message):
    row = await services.active_auto_order(m.from_user.id)
    if not row:
        return await m.answer("Фото получено, но активной автоаренды нет. Если нужна помощь — /support.")
    try:
        f = await bot.download(m.photo[-1])
        text = tonconnect.decode_qr(f.read())
    except tonconnect.TcError as e:
        return await m.answer(f"❌ {esc(e)}")
    except Exception:
        log.exception("qr")
        return await m.answer("❌ Не удалось прочитать QR-код. Пришлите ссылку через Copy Link.")
    await handle_connect(m, text)


@r.callback_query(F.data.startswith("adm:"))
async def admin_action(c: CallbackQuery):
    if not await is_admin(c.from_user.id):
        return await c.answer("Нет доступа", show_alert=True)
    _, action, oid = c.data.split(":")
    o = await services.admin_set_status(c.from_user.id, int(oid), action)
    if not o:
        return await c.answer("Действие уже выполнено или недоступно", show_alert=True)
    async with Session() as s:
        l = await s.get(Lot, o.lot_id)
        u = await s.get(User, o.user_id)
    await c.message.edit_text(order_text(o, l, u), reply_markup=admin_kb(o))
    await c.answer("Готово")
    msg = {"deliver": f"🎉 Аренда <b>{esc(l.title)}</b> активирована на {o.days} сут. Заказ {o.code}.",
           "cancel": f"Заказ {o.code} отменён. Если вы уже оплатили — напишите /support.",
           "close": f"Аренда {o.code} завершена. Спасибо, что выбрали RENT UP!"}[action]
    await safe_send(o.user_id, msg)


async def safe_send(chat_id: int, text: str, **kw):
    try:
        await bot.send_message(chat_id, text, **kw)
    except Exception as e:
        log.warning("не удалось отправить %s: %s", chat_id, e)


async def notify(event: str, order_id: int):
    """Уведомления по событиям заказа. Каждое отправляется только один раз."""
    if not await services.once(f"{event}:{order_id}"):
        return
    async with Session() as s:
        o = await s.get(Order, order_id)
        l = await s.get(Lot, o.lot_id)
        u = await s.get(User, o.user_id)
    if event == "paid":
        await safe_send(o.user_id, f"✅ Оплата за заказ <b>{o.code}</b> получена!\n{esc(l.title)}, {o.days} сут.\n"
                                   "Администратор скоро выдаст аренду — мы пришлём сообщение.")
        if config.ADMIN_ID:
            await safe_send(config.ADMIN_ID, "💰 Новая оплата!\n" + order_text(o, l, u), reply_markup=admin_kb(o))
    elif event == "paid_auto":
        name = esc(l.title)
        await safe_send(o.user_id,
            f"✅ Оплата за заказ <b>{o.code}</b> получена! {name} ваш на {o.days} сут.\n\n"
            "<b>Как поставить юзернейм себе (2 минуты):</b>\n"
            "1. Откройте в браузере <b>fragment.com</b> и войдите своим Telegram (Log in).\n"
            "2. Нажмите <b>Connect TON</b>. Свой кошелёк НЕ выбирайте — найдите QR-код и нажмите <b>Copy Link</b> "
            "(или сделайте скриншот QR-кода).\n"
            "3. Пришлите эту ссылку или скриншот сюда, в бот.\n"
            f"4. Когда бот ответит «Подключено», на Fragment откройте <b>My Assets</b> → {name} → "
            "<b>Assign to Telegram</b> (Назначить в Telegram) → выберите свой аккаунт.\n\n"
            "Ссылка живёт несколько минут — присылайте сразу. Бот никогда не просит сид-фразу, пароли и коды Telegram.")
        if config.ADMIN_ID:
            await safe_send(config.ADMIN_ID, "🤖 Автоаренда оплачена, клиент подключает сам:\n" + order_text(o, l, u),
                            reply_markup=unplug_kb(o))
    elif event == "auto_ended":
        await safe_send(o.user_id, f"Срок аренды <b>{esc(l.title)}</b> закончился (заказ {o.code}). "
                                   "Юзернейм отключён. Спасибо, что выбрали RENT UP!")
        if config.ADMIN_ID:
            await safe_send(config.ADMIN_ID, f"🤖 Автоаренда {o.code} ({esc(l.title)}) завершена: кошелёк отключён от Fragment клиента. "
                                             "Проверьте, что юзернейм пропал у клиента.")
    elif event == "expired":
        await safe_send(o.user_id, f"Бронь по заказу {o.code} снята: оплата не поступила вовремя. "
                                   "Если вы уже отправили TON — напишите /support с номером заказа.")
    elif event == "soon":
        await safe_send(o.user_id, f"⏰ Аренда <b>{esc(l.title)}</b> закончится в течение 6 часов (заказ {o.code}).")
    elif event == "ended":
        await safe_send(o.user_id, f"Срок аренды <b>{esc(l.title)}</b> закончился (заказ {o.code}). "
                                   "Пожалуйста, верните актив владельцу.")
        if config.ADMIN_ID:
            await safe_send(config.ADMIN_ID, "⏰ Срок вышел, забери актив:\n" + order_text(o, l, u),
                            reply_markup=admin_kb(o))


@r.message(F.reply_to_message & F.text)
async def admin_reply(m: Message):
    """Админ отвечает реплаем на сообщение поддержки — ответ уходит пользователю."""
    if not await is_admin(m.from_user.id):
        return await other(m)
    src = m.reply_to_message.text or ""
    if "#u" not in src:
        return
    try:
        uid = int(src.split("#u", 1)[1].split()[0])
    except (ValueError, IndexError):
        return
    async with Session() as s:
        s.add(SupportMessage(user_id=uid, text=m.text, from_admin=True))
        await s.commit()
    await safe_send(uid, "💬 <b>Ответ поддержки:</b>\n" + esc(m.text))
    await m.answer("Ответ отправлен.")


@r.message(F.text & ~F.text.startswith("/"))
async def other(m: Message):
    if m.from_user.id in support_wait:
        support_wait.discard(m.from_user.id)
        async with Session() as s:
            s.add(SupportMessage(user_id=m.from_user.id, text=m.text))
            await s.commit()
        if config.ADMIN_ID:
            who = f"@{esc(m.from_user.username)}" if m.from_user.username else esc(m.from_user.full_name)
            await safe_send(config.ADMIN_ID, f"🆘 Поддержка от {who} #u{m.from_user.id}\n\n{esc(m.text)}\n\n"
                                             "<i>Ответьте реплаем на это сообщение.</i>")
        return await m.answer("Сообщение отправлено. Ответ придёт сюда.")
    await m.answer("Не понял сообщение. Откройте маркетплейс или используйте /help.", reply_markup=app_kb())


@r.message(F.text.startswith("/"))
async def unknown_cmd(m: Message):
    await m.answer("Неизвестная команда. Доступно: /start, /help, /profile, /support")


async def setup_webhook():
    if not config.BOT_TOKEN or not config.PUBLIC_URL:
        log.warning("нет TELEGRAM_BOT_TOKEN или PUBLIC_URL — вебхук не установлен")
        return
    from aiogram.types import BotCommand, MenuButtonWebApp
    await bot.set_webhook(f"{config.PUBLIC_URL}/tg/webhook", secret_token=config.WEBHOOK_SECRET,
                          drop_pending_updates=True, allowed_updates=["message", "callback_query"])
    await bot.set_my_commands([BotCommand(command="start", description="Запуск"),
                               BotCommand(command="help", description="Помощь"),
                               BotCommand(command="profile", description="Профиль"),
                               BotCommand(command="support", description="Поддержка")])
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
        text="RENT UP", web_app=WebAppInfo(url=config.PUBLIC_URL + "/")))
    log.info("вебхук установлен")
