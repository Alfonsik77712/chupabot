import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)

# =====================================================================
#                              НАСТРОЙКИ
# =====================================================================
BOT_TOKEN = "9199283185:AAEhCmxC6TzqnMeFJyNs2YtuA6W6AvxylMQ"
MAIN_ADMIN_ID = 6210475048  # ВСТАВЬ_СВОЙ_TG_ID

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "applications.db")
BANNER_PATH = os.path.join(BASE_DIR, "banner.jpg")  # картинка на главном экране (необязательно)
TIMEZONE = "Europe/Moscow"  # часовой пояс для дат в заявках
PAGE_SIZE = 8  # заявок на странице списка
ALLOW_MULTIPLE_PENDING = False  # True — можно подавать новую заявку, пока старая не проверена

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo(TIMEZONE)
except Exception:
    TZ = timezone(timedelta(hours=3))

LINE = "━━━━━━━━━━━━━━━━━━"
STATUS = {
    "pending": "⏳ Не проверена",
    "approved": "✅ Одобрена",
    "rejected": "🔴 Отклонена",
}
ICON = {"pending": "⏳", "approved": "✅", "rejected": "🔴"}
PIC_NAMES = {1: "Ввод промокода", 2: "Отыгрыш промокода"}

user_r = Router()
admin_r = Router()
fallback_r = Router()

USER_CMDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="apply", description="Подать заявку"),
    BotCommand(command="myapplications", description="Мои заявки"),
    BotCommand(command="cancel", description="Отменить заполнение"),
]
ADMIN_CMDS = USER_CMDS + [
    BotCommand(command="admin", description="Админ-панель"),
    BotCommand(command="applications", description="Новые заявки"),
    BotCommand(command="history", description="История по юзернейму"),
    BotCommand(command="ban", description="Заблокировать"),
    BotCommand(command="unban", description="Разблокировать"),
    BotCommand(command="comment", description="Рассылка всем"),
    BotCommand(command="addadmin", description="Выдать админку"),
    BotCommand(command="removeadmin", description="Забрать админку"),
]


# =====================================================================
#                             БАЗА ДАННЫХ
# =====================================================================
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def q(sql, args=(), one=False):
    conn = db()
    try:
        cur = conn.execute(sql, args)
        res = cur.fetchone() if one else cur.fetchall()
        conn.commit()
        return res
    finally:
        conn.close()


def ex(sql, args=()):
    conn = db()
    try:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def init_db():
    conn = db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            banned INTEGER DEFAULT 0,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS admins (
            tg_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER,
            username TEXT,
            full_name TEXT,
            nick TEXT,
            photo1 TEXT,
            photo2 TEXT,
            status TEXT DEFAULT 'pending',
            comment TEXT,
            processed_by INTEGER,
            processed_at TEXT,
            created_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def now_str():
    return datetime.now(TZ).strftime("%d.%m.%Y %H:%M")


def is_admin(uid: int) -> bool:
    if uid == MAIN_ADMIN_ID:
        return True
    return q("SELECT 1 FROM admins WHERE tg_id=?", (uid,), one=True) is not None


def is_banned(uid: int) -> bool:
    r = q("SELECT banned FROM users WHERE tg_id=?", (uid,), one=True)
    return bool(r and r["banned"])


def parse_target(arg: str):
    """@username или числовой ID -> tg_id (или None)."""
    arg = (arg or "").strip()
    if not arg:
        return None
    if arg.isdigit():
        return int(arg)
    r = q("SELECT tg_id FROM users WHERE username=?", (arg.lstrip("@").lower(),), one=True)
    return r["tg_id"] if r else None


# =====================================================================
#                         ВСПОМОГАТЕЛЬНОЕ ОФОРМЛЕНИЕ
# =====================================================================
def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def user_link(uid, name, username) -> str:
    link = f'<a href="tg://user?id={uid}">{esc(name or "Без имени")}</a>'
    if username:
        link += f" (@{esc(username)})"
    return link


def kb(*rows) -> InlineKeyboardMarkup:
    """kb([("Текст", "data"), ...], [...])"""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


async def safe_delete(m: Message):
    try:
        await m.delete()
    except Exception:
        pass


BANNER_ID = None


def banner_media():
    if BANNER_ID:
        return BANNER_ID
    if os.path.exists(BANNER_PATH):
        return FSInputFile(BANNER_PATH)
    return None


def _cache_banner(photo, msg):
    global BANNER_ID
    if isinstance(photo, FSInputFile) and isinstance(msg, Message) and msg.photo:
        BANNER_ID = msg.photo[-1].file_id


async def screen(bot: Bot, chat_id: int, message_id, text: str, markup=None, photo=None) -> int:
    """Показывает экран в одном сообщении: редактирует его, а если нельзя
    (например, было фото, а нужен текст) — удаляет и отправляет новое.
    Возвращает id сообщения с экраном."""
    if message_id:
        try:
            if photo:
                res = await bot.edit_message_media(
                    media=InputMediaPhoto(media=photo, caption=text, parse_mode=ParseMode.HTML),
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=markup,
                )
                _cache_banner(photo, res)
            else:
                await bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup)
            return message_id
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return message_id
            try:
                await bot.delete_message(chat_id, message_id)
            except Exception:
                pass
    if photo:
        sent = await bot.send_photo(chat_id, photo, caption=text, reply_markup=markup)
        _cache_banner(photo, sent)
    else:
        sent = await bot.send_message(chat_id, text, reply_markup=markup)
    return sent.message_id


async def panel(bot: Bot, state: FSMContext, chat_id: int, text: str, markup=None, photo=None):
    """Обновляет «панель» — главное сообщение текущего диалога."""
    d = await state.get_data()
    mid = await screen(bot, chat_id, d.get("panel"), text, markup, photo)
    await state.update_data(panel=mid)
    return mid


async def tell(bot: Bot, uid: int, text: str, markup=None):
    try:
        await bot.send_message(uid, text, reply_markup=markup)
        return True
    except Exception:
        return False


# =====================================================================
#                              ТЕКСТЫ И КАРТОЧКИ
# =====================================================================
WELCOME = (
    "👋 <b>Добро пожаловать!</b>\n"
    f"{LINE}\n"
    "Здесь можно подать заявку и следить за её статусом.\n\n"
    "Выберите действие ниже 👇"
)


def main_menu(uid: int):
    rows = [
        [("📝 Подать заявку", "apply:start")],
        [("📋 Мои заявки", "my:list")],
    ]
    if is_admin(uid):
        rows.append([("🛠 Админ-панель", "adm:panel")])
    return kb(*rows)


def step_text(n: int, title: str, hint: str = "", warn: str = "") -> str:
    bar = "▰" * n + "▱" * (3 - n)
    text = f"📝 <b>Заявка</b> · шаг {n}/3\n{bar}\n{LINE}\n\n<b>{title}</b>"
    if hint:
        text += f"\n<i>{hint}</i>"
    if warn:
        text += f"\n\n⚠️ {warn}"
    return text


def pic_row(prefix: str, active: int):
    return [
        (("🟢 " if active == 1 else "") + "1 · Ввод", f"{prefix}:1"),
        (("🟢 " if active == 2 else "") + "2 · Отыгрыш", f"{prefix}:2"),
    ]


def admin_card(r) -> str:
    lines = [
        f"<b>📄 Заявка #{r['id']}</b>",
        LINE,
        f"👤 <b>Пользователь:</b> {user_link(r['tg_id'], r['full_name'], r['username'])}",
        f"🆔 <b>Telegram ID:</b> <code>{r['tg_id']}</code>",
        f"🏷 <b>Ник:</b> {esc(r['nick'])}",
        f"🕒 <b>Дата подачи:</b> {r['created_at']}",
        f"📌 <b>Статус:</b> {STATUS[r['status']]}",
    ]
    if r["processed_by"]:
        lines.append(f"🛡 <b>Обработал:</b> <code>{r['processed_by']}</code> — {r['processed_at']}")
    if r["comment"]:
        lines.append(f"💬 <b>Комментарий администратора:</b>\n{esc(r['comment'])}")
    return "\n".join(lines)


def user_card(r) -> str:
    lines = [
        f"<b>📄 Заявка #{r['id']}</b>",
        LINE,
        f"🏷 <b>Ник:</b> {esc(r['nick'])}",
        f"🕒 <b>Дата подачи:</b> {r['created_at']}",
        f"📌 <b>Статус:</b> {STATUS[r['status']]}",
    ]
    if r["processed_at"]:
        lines.append(f"🛡 <b>Проверена:</b> {r['processed_at']}")
    if r["comment"]:
        lines.append(f"💬 <b>Комментарий администратора:</b>\n{esc(r['comment'])}")
    return "\n".join(lines)


async def show_app(bot, chat_id, message_id, app_id, pic=1, admin=False, flt="new", page=0, viewer=None):
    r = q("SELECT * FROM applications WHERE id=?", (app_id,), one=True)
    if not r or (not admin and r["tg_id"] != viewer):
        back = kb([("« Назад", "adm:panel" if admin else "my:list")])
        return await screen(bot, chat_id, message_id, "😕 Заявка не найдена.", back)

    pic = 2 if pic == 2 else 1
    text = (admin_card(r) if admin else user_card(r)) + f"\n{LINE}\n🖼 <i>Сейчас показан скрин: {PIC_NAMES[pic]}</i>"
    photo = r["photo1"] if pic == 1 else r["photo2"]

    if admin:
        rows = [pic_row(f"adm:app:{app_id}:{flt}:{page}", pic)]
        acts = []
        if r["status"] != "approved":
            acts.append(("✅ Одобрить", f"adm:ok:{app_id}:{flt}:{page}"))
        if r["status"] != "rejected":
            acts.append(("🔴 Отклонить", f"adm:no:{app_id}:{flt}:{page}"))
        if acts:
            rows.append(acts)
        banned = is_banned(r["tg_id"])
        rows.append(
            [
                ("📂 История", f"adm:uhist:{r['tg_id']}"),
                ("♻️ Разбанить" if banned else "🚫 Бан", f"adm:ban:{r['tg_id']}:{app_id}:{flt}:{page}"),
            ]
        )
        rows.append([("« К списку", f"adm:list:{flt}:{page}")])
    else:
        rows = [pic_row(f"my:view:{app_id}", pic), [("« Мои заявки", "my:list")]]
    return await screen(bot, chat_id, message_id, text, kb(*rows), photo)


# =====================================================================
#                               СОСТОЯНИЯ
# =====================================================================
class Form(StatesGroup):
    nick = State()
    shot1 = State()
    shot2 = State()
    confirm = State()


class AdminS(StatesGroup):
    reject = State()
    hist = State()
    broadcast = State()


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        return bool(event.from_user) and is_admin(event.from_user.id)


admin_r.message.filter(IsAdmin())
admin_r.callback_query.filter(IsAdmin())


class AccessMiddleware(BaseMiddleware):
    """Запоминает пользователей и не пускает забаненных."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user and not user.is_bot:
            ex(
                "INSERT INTO users (tg_id, username, full_name, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name",
                (user.id, (user.username or "").lower(), user.full_name, now_str()),
            )
            if is_banned(user.id) and not is_admin(user.id):
                if isinstance(event, CallbackQuery):
                    await event.answer("⛔ Вы заблокированы", show_alert=True)
                elif isinstance(event, Message):
                    await event.answer("⛔ Вы заблокированы в этом боте.")
                return
        return await handler(event, data)


# =====================================================================
#                         ПОЛЬЗОВАТЕЛЬ: ГЛАВНОЕ МЕНЮ
# =====================================================================
@user_r.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await screen(bot, m.chat.id, None, WELCOME, main_menu(m.from_user.id), banner_media())


@user_r.callback_query(F.data == "menu:main")
async def cb_main(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await cb.answer()
    await screen(bot, cb.message.chat.id, cb.message.message_id, WELCOME, main_menu(cb.from_user.id), banner_media())


@user_r.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@user_r.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await screen(bot, m.chat.id, None, "❎ Отменено.\n\n" + WELCOME, main_menu(m.from_user.id), banner_media())


# =====================================================================
#                         ПОЛЬЗОВАТЕЛЬ: ФОРМА ЗАЯВКИ
# =====================================================================
CANCEL_KB = kb([("✖️ Отмена", "apply:cancel")])


async def begin_apply(bot: Bot, state: FSMContext, chat_id: int, message_id, uid: int):
    await state.clear()
    if not ALLOW_MULTIPLE_PENDING:
        pending = q("SELECT COUNT(*) c FROM applications WHERE tg_id=? AND status='pending'", (uid,), one=True)["c"]
        if pending:
            text = (
                "⏳ <b>У вас уже есть заявка на рассмотрении</b>\n"
                f"{LINE}\n"
                "Дождитесь, пока администратор её проверит, — после этого можно будет подать новую."
            )
            return await screen(bot, chat_id, message_id, text, kb([("📋 Мои заявки", "my:list")], [("« Меню", "menu:main")]))
    await state.set_state(Form.nick)
    mid = await screen(bot, chat_id, message_id, step_text(1, "Ваш ник?", "Напишите его одним сообщением"), CANCEL_KB)
    await state.update_data(panel=mid)


@user_r.message(Command("apply"))
async def cmd_apply(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await begin_apply(bot, state, m.chat.id, None, m.from_user.id)


@user_r.callback_query(F.data.in_({"apply:start", "apply:redo"}))
async def cb_apply_start(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer()
    await begin_apply(bot, state, cb.message.chat.id, cb.message.message_id, cb.from_user.id)


@user_r.callback_query(F.data == "apply:cancel")
async def cb_apply_cancel(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await cb.answer("Отменено")
    await screen(bot, cb.message.chat.id, cb.message.message_id, WELCOME, main_menu(cb.from_user.id), banner_media())


@user_r.message(Form.nick, F.text)
async def f_nick(m: Message, state: FSMContext, bot: Bot):
    nick = m.text.strip()
    await safe_delete(m)
    if not 2 <= len(nick) <= 32 or nick.startswith("/"):
        return await panel(
            bot, state, m.chat.id,
            step_text(1, "Ваш ник?", "Напишите его одним сообщением", "Ник должен быть от 2 до 32 символов."),
            CANCEL_KB,
        )
    await state.update_data(nick=nick)
    await state.set_state(Form.shot1)
    await panel(bot, state, m.chat.id, step_text(2, "Скрин ввода промокода", "Отправьте скриншот как фото 📸"), CANCEL_KB)


@user_r.message(Form.nick)
async def f_nick_bad(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await panel(
        bot, state, m.chat.id,
        step_text(1, "Ваш ник?", "Напишите его одним сообщением", "Нужен обычный текст."),
        CANCEL_KB,
    )


@user_r.message(Form.shot1, F.photo)
async def f_shot1(m: Message, state: FSMContext, bot: Bot):
    await state.update_data(shot1=m.photo[-1].file_id)
    await safe_delete(m)
    await state.set_state(Form.shot2)
    await panel(bot, state, m.chat.id, step_text(3, "Скрин отыгрыша промокода", "Отправьте скриншот как фото 📸"), CANCEL_KB)


@user_r.message(Form.shot1)
async def f_shot1_bad(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await panel(
        bot, state, m.chat.id,
        step_text(2, "Скрин ввода промокода", "Отправьте скриншот как фото 📸", "Нужно именно фото (не файл и не текст)."),
        CANCEL_KB,
    )


def confirm_text(d: dict, pic: int) -> str:
    return (
        "🔎 <b>Проверьте заявку</b>\n"
        f"{LINE}\n"
        f"🏷 <b>Ник:</b> {esc(d.get('nick'))}\n"
        "🖼 <b>Скриншоты:</b> 2 шт. — переключайте кнопками ниже\n"
        f"👁 <i>Сейчас: {PIC_NAMES[pic]}</i>\n\n"
        "Всё верно? Нажмите «Отправить»."
    )


def confirm_kb(pic: int):
    return kb(
        pic_row("apply:pic", pic),
        [("✅ Отправить", "apply:send"), ("✏️ Заново", "apply:redo")],
        [("✖️ Отмена", "apply:cancel")],
    )


@user_r.message(Form.shot2, F.photo)
async def f_shot2(m: Message, state: FSMContext, bot: Bot):
    await state.update_data(shot2=m.photo[-1].file_id)
    await safe_delete(m)
    await state.set_state(Form.confirm)
    d = await state.get_data()
    await panel(bot, state, m.chat.id, confirm_text(d, 1), confirm_kb(1), d["shot1"])


@user_r.message(Form.shot2)
async def f_shot2_bad(m: Message, state: FSMContext, bot: Bot):
    await safe_delete(m)
    await panel(
        bot, state, m.chat.id,
        step_text(3, "Скрин отыгрыша промокода", "Отправьте скриншот как фото 📸", "Нужно именно фото (не файл и не текст)."),
        CANCEL_KB,
    )


@user_r.message(Form.confirm)
async def f_confirm_msgs(m: Message):
    await safe_delete(m)


@user_r.callback_query(F.data.startswith("apply:pic:"), Form.confirm)
async def cb_apply_pic(cb: CallbackQuery, state: FSMContext, bot: Bot):
    pic = 2 if cb.data.endswith(":2") else 1
    d = await state.get_data()
    await cb.answer()
    mid = await screen(bot, cb.message.chat.id, cb.message.message_id, confirm_text(d, pic), confirm_kb(pic), d[f"shot{pic}"])
    await state.update_data(panel=mid)


async def notify_admins(bot: Bot, app_id: int, nick: str, u):
    ids = {MAIN_ADMIN_ID} | {r["tg_id"] for r in q("SELECT tg_id FROM admins")}
    text = (
        f"🔔 <b>Новая заявка #{app_id}</b>\n{LINE}\n"
        f"👤 {user_link(u.id, u.full_name, u.username)}\n"
        f"🏷 <b>Ник:</b> {esc(nick)}"
    )
    for aid in ids:
        await tell(bot, aid, text, kb([("📂 Открыть заявку", f"adm:app:{app_id}:new:0:1")]))


@user_r.callback_query(F.data == "apply:send", Form.confirm)
async def cb_apply_send(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    if not all(d.get(k) for k in ("nick", "shot1", "shot2")):
        await cb.answer("Что-то пошло не так, начните заново", show_alert=True)
        return await begin_apply(bot, state, cb.message.chat.id, cb.message.message_id, cb.from_user.id)
    u = cb.from_user
    app_id = ex(
        "INSERT INTO applications (tg_id, username, full_name, nick, photo1, photo2, status, created_at) "
        "VALUES (?,?,?,?,?,?,'pending',?)",
        (u.id, (u.username or "").lower(), u.full_name, d["nick"], d["shot1"], d["shot2"], now_str()),
    )
    await state.clear()
    await cb.answer("Заявка отправлена ✅")
    text = (
        f"🎉 <b>Заявка #{app_id} отправлена!</b>\n{LINE}\n"
        f"🏷 <b>Ник:</b> {esc(d['nick'])}\n"
        f"📌 <b>Статус:</b> {STATUS['pending']}\n\n"
        "Мы сообщим вам, как только администратор её проверит."
    )
    await screen(
        bot, cb.message.chat.id, cb.message.message_id, text,
        kb([("📋 Мои заявки", "my:list")], [("« Меню", "menu:main")]),
    )
    await notify_admins(bot, app_id, d["nick"], u)


# =====================================================================
#                         ПОЛЬЗОВАТЕЛЬ: МОИ ЗАЯВКИ
# =====================================================================
async def my_list_screen(bot: Bot, chat_id: int, message_id, uid: int):
    rows = q(
        "SELECT id, nick, status, created_at FROM applications WHERE tg_id=? ORDER BY id DESC LIMIT 20", (uid,)
    )
    if not rows:
        text = f"📋 <b>Мои заявки</b>\n{LINE}\nУ вас пока нет заявок."
        return await screen(bot, chat_id, message_id, text, kb([("📝 Подать заявку", "apply:start")], [("« Меню", "menu:main")]))
    text = f"📋 <b>Мои заявки</b>\n{LINE}\nВсего: <b>{len(rows)}</b>\n\nВыберите заявку 👇"
    buttons = [
        [(f"{ICON[r['status']]} #{r['id']} · {r['nick'][:18]} · {r['created_at'][:5]}", f"my:view:{r['id']}:1")]
        for r in rows
    ]
    buttons.append([("« Меню", "menu:main")])
    await screen(bot, chat_id, message_id, text, kb(*buttons))


@user_r.message(Command("myapplications"))
async def cmd_my(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await my_list_screen(bot, m.chat.id, None, m.from_user.id)


@user_r.callback_query(F.data == "my:list")
async def cb_my_list(cb: CallbackQuery, bot: Bot):
    await cb.answer()
    await my_list_screen(bot, cb.message.chat.id, cb.message.message_id, cb.from_user.id)


@user_r.callback_query(F.data.startswith("my:view:"))
async def cb_my_view(cb: CallbackQuery, bot: Bot):
    _, _, app_id, pic = cb.data.split(":")
    await cb.answer()
    await show_app(bot, cb.message.chat.id, cb.message.message_id, int(app_id), int(pic), False, viewer=cb.from_user.id)


# =====================================================================
#                          АДМИН: ПАНЕЛЬ И СПИСКИ
# =====================================================================
FILTERS = {
    "new": ("status='pending'", "📥 Новые заявки"),
    "ok": ("status='approved'", "✅ Одобренные заявки"),
    "no": ("status='rejected'", "🔴 Отклонённые заявки"),
    "all": ("1=1", "📚 Все заявки"),
}


def stats():
    r = q(
        "SELECT COUNT(*) t, SUM(status='pending') p, SUM(status='approved') a, SUM(status='rejected') r FROM applications",
        one=True,
    )
    users = q("SELECT COUNT(*) c FROM users", one=True)["c"]
    return {"t": r["t"] or 0, "p": r["p"] or 0, "a": r["a"] or 0, "r": r["r"] or 0, "u": users}


async def panel_screen(bot: Bot, chat_id: int, message_id):
    s = stats()
    text = (
        f"🛠 <b>Админ-панель</b>\n{LINE}\n"
        f"📥 Ждут проверки: <b>{s['p']}</b>\n"
        f"✅ Одобрено: <b>{s['a']}</b>\n"
        f"🔴 Отклонено: <b>{s['r']}</b>\n"
        f"📊 Всего заявок: <b>{s['t']}</b>\n"
        f"👥 Пользователей: <b>{s['u']}</b>"
    )
    markup = kb(
        [(f"📥 Новые ({s['p']})", "adm:list:new:0"), ("📚 Все", "adm:list:all:0")],
        [("✅ Одобренные", "adm:list:ok:0"), ("🔴 Отклонённые", "adm:list:no:0")],
        [("🔍 История по юзернейму", "adm:hist")],
        [("📣 Рассылка", "adm:bc"), ("👥 Админы", "adm:admins")],
        [("« Меню", "menu:main")],
    )
    return await screen(bot, chat_id, message_id, text, markup)


def where_for(flt: str):
    if flt.startswith("u") and flt[1:].isdigit():
        uid = int(flt[1:])
        u = q("SELECT * FROM users WHERE tg_id=?", (uid,), one=True)
        name = f"@{u['username']}" if u and u["username"] else (u["full_name"] if u else str(uid))
        return "tg_id=?", (uid,), f"📂 История · {esc(name)}"
    cond, title = FILTERS.get(flt, FILTERS["new"])
    return cond, (), title


async def list_screen(bot: Bot, chat_id: int, message_id, flt: str, page: int):
    cond, args, title = where_for(flt)
    total = q(f"SELECT COUNT(*) c FROM applications WHERE {cond}", args, one=True)["c"]
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    rows = q(
        f"SELECT id, nick, status, created_at FROM applications WHERE {cond} ORDER BY id DESC LIMIT ? OFFSET ?",
        args + (PAGE_SIZE, page * PAGE_SIZE),
    )
    text = f"<b>{title}</b>\n{LINE}\nВсего: <b>{total}</b>"
    if pages > 1:
        text += f" · стр. {page + 1}/{pages}"
    text += "\n\nВыберите заявку 👇" if total else "\n\nЗдесь пока пусто."
    buttons = [
        [(f"{ICON[r['status']]} #{r['id']} · {r['nick'][:18]} · {r['created_at'][:5]}", f"adm:app:{r['id']}:{flt}:{page}:1")]
        for r in rows
    ]
    if pages > 1:
        buttons.append(
            [
                ("◀️", f"adm:list:{flt}:{page - 1}") if page > 0 else ("·", "noop"),
                (f"{page + 1}/{pages}", "noop"),
                ("▶️", f"adm:list:{flt}:{page + 1}") if page < pages - 1 else ("·", "noop"),
            ]
        )
    buttons.append([("« Панель", "adm:panel")])
    await screen(bot, chat_id, message_id, text, kb(*buttons))


@admin_r.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await panel_screen(bot, m.chat.id, None)


@admin_r.message(Command("applications"))
async def cmd_applications(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await list_screen(bot, m.chat.id, None, "new", 0)


@admin_r.callback_query(F.data == "adm:panel")
async def cb_panel(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    await cb.answer()
    await panel_screen(bot, cb.message.chat.id, cb.message.message_id)


@admin_r.callback_query(F.data.startswith("adm:list:"))
async def cb_list(cb: CallbackQuery, bot: Bot):
    _, _, flt, page = cb.data.split(":")
    await cb.answer()
    await list_screen(bot, cb.message.chat.id, cb.message.message_id, flt, int(page))


@admin_r.callback_query(F.data.startswith("adm:app:"))
async def cb_app(cb: CallbackQuery, bot: Bot):
    _, _, app_id, flt, page, pic = cb.data.split(":")
    await cb.answer()
    await show_app(bot, cb.message.chat.id, cb.message.message_id, int(app_id), int(pic), True, flt, int(page))


# ----------------------- решения по заявке -----------------------
@admin_r.callback_query(F.data.startswith("adm:ok:"))
async def cb_approve(cb: CallbackQuery, bot: Bot):
    _, _, app_id, flt, page = cb.data.split(":")
    r = q("SELECT * FROM applications WHERE id=?", (int(app_id),), one=True)
    if not r:
        return await cb.answer("Заявка не найдена", show_alert=True)
    ex(
        "UPDATE applications SET status='approved', comment=NULL, processed_by=?, processed_at=? WHERE id=?",
        (cb.from_user.id, now_str(), r["id"]),
    )
    await cb.answer("Заявка одобрена ✅")
    await tell(
        bot, r["tg_id"],
        f"✅ <b>Ваша заявка #{r['id']} одобрена!</b>",
        kb([("📋 Мои заявки", "my:list")]),
    )
    await show_app(bot, cb.message.chat.id, cb.message.message_id, r["id"], 1, True, flt, int(page))


@admin_r.callback_query(F.data.startswith("adm:no:"))
async def cb_reject_ask(cb: CallbackQuery, state: FSMContext, bot: Bot):
    _, _, app_id, flt, page = cb.data.split(":")
    await cb.answer()
    await state.set_state(AdminS.reject)
    await state.update_data(app_id=int(app_id), flt=flt, page=int(page), panel=cb.message.message_id)
    text = (
        f"🔴 <b>Отклонение заявки #{app_id}</b>\n{LINE}\n"
        "Напишите причину отказа — пользователь увидит её как комментарий администратора."
    )
    mid = await screen(
        bot, cb.message.chat.id, cb.message.message_id, text,
        kb([("➡️ Без комментария", "adm:rskip")], [("✖️ Отмена", "adm:rcancel")]),
    )
    await state.update_data(panel=mid)


async def do_reject(bot: Bot, state: FSMContext, chat_id: int, admin_id: int, comment):
    d = await state.get_data()
    await state.clear()
    r = q("SELECT * FROM applications WHERE id=?", (d.get("app_id"),), one=True)
    if not r:
        return
    ex(
        "UPDATE applications SET status='rejected', comment=?, processed_by=?, processed_at=? WHERE id=?",
        (comment, admin_id, now_str(), r["id"]),
    )
    text = f"🔴 <b>Ваша заявка #{r['id']} отклонена</b>"
    if comment:
        text += f"\n{LINE}\n💬 <b>Комментарий администратора:</b>\n{esc(comment)}"
    await tell(bot, r["tg_id"], text, kb([("📝 Подать заново", "apply:start")], [("📋 Мои заявки", "my:list")]))
    await show_app(bot, chat_id, d.get("panel"), r["id"], 1, True, d.get("flt", "new"), int(d.get("page", 0)))


@admin_r.callback_query(F.data == "adm:rskip", AdminS.reject)
async def cb_reject_skip(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer("Заявка отклонена")
    await do_reject(bot, state, cb.message.chat.id, cb.from_user.id, None)


@admin_r.callback_query(F.data == "adm:rcancel", AdminS.reject)
async def cb_reject_cancel(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    await cb.answer()
    await show_app(bot, cb.message.chat.id, cb.message.message_id, d["app_id"], 1, True, d["flt"], d["page"])


@admin_r.callback_query(F.data.startswith("adm:ban:"))
async def cb_ban_toggle(cb: CallbackQuery, bot: Bot):
    _, _, uid, app_id, flt, page = cb.data.split(":")
    uid = int(uid)
    if is_admin(uid):
        return await cb.answer("Админа забанить нельзя", show_alert=True)
    new = 0 if is_banned(uid) else 1
    ex("UPDATE users SET banned=? WHERE tg_id=?", (new, uid))
    await cb.answer("Пользователь заблокирован 🚫" if new else "Пользователь разблокирован ♻️")
    await show_app(bot, cb.message.chat.id, cb.message.message_id, int(app_id), 1, True, flt, int(page))


@admin_r.callback_query(F.data.startswith("adm:uhist:"))
async def cb_user_hist(cb: CallbackQuery, bot: Bot):
    uid = cb.data.split(":")[2]
    await cb.answer()
    await list_screen(bot, cb.message.chat.id, cb.message.message_id, f"u{uid}", 0)


# ----------------------- история по юзернейму -----------------------
@admin_r.callback_query(F.data == "adm:hist")
async def cb_hist_ask(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer()
    await state.set_state(AdminS.hist)
    text = f"🔍 <b>История заявок</b>\n{LINE}\nОтправьте <b>@username</b> или Telegram ID пользователя."
    mid = await screen(bot, cb.message.chat.id, cb.message.message_id, text, kb([("« Панель", "adm:panel")]))
    await state.update_data(panel=mid)


@admin_r.message(Command("history"))
async def cmd_history(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    if not command.args:
        text = f"🔍 <b>История заявок</b>\n{LINE}\nИспользование: <code>/history @username</code>"
        return await screen(bot, m.chat.id, None, text, kb([("« Панель", "adm:panel")]))
    uid = parse_target(command.args)
    if uid is None:
        return await screen(bot, m.chat.id, None, "😕 Пользователь не найден (он должен был запускать бота).", kb([("« Панель", "adm:panel")]))
    await list_screen(bot, m.chat.id, None, f"u{uid}", 0)


# ----------------------- бан командами -----------------------
@admin_r.message(Command("ban"))
async def cmd_ban(m: Message, command: CommandObject, bot: Bot):
    await safe_delete(m)
    uid = parse_target(command.args)
    if uid is None:
        return await tell(bot, m.chat.id, "Использование: <code>/ban @username</code> (или ID). Пользователь должен был запускать бота.")
    if is_admin(uid):
        return await tell(bot, m.chat.id, "⚠️ Админа забанить нельзя.")
    ex("UPDATE users SET banned=1 WHERE tg_id=?", (uid,))
    await tell(bot, m.chat.id, f"🚫 Пользователь <code>{uid}</code> заблокирован.")


@admin_r.message(Command("unban"))
async def cmd_unban(m: Message, command: CommandObject, bot: Bot):
    await safe_delete(m)
    uid = parse_target(command.args)
    if uid is None:
        return await tell(bot, m.chat.id, "Использование: <code>/unban @username</code> (или ID).")
    ex("UPDATE users SET banned=0 WHERE tg_id=?", (uid,))
    await tell(bot, m.chat.id, f"♻️ Пользователь <code>{uid}</code> разблокирован.")


# ----------------------- админы (только главный) -----------------------
async def admins_screen(bot: Bot, chat_id: int, message_id):
    lines = [f"👥 <b>Администраторы</b>\n{LINE}"]
    main = q("SELECT * FROM users WHERE tg_id=?", (MAIN_ADMIN_ID,), one=True)
    lines.append(
        "👑 <b>Главный:</b> "
        + (user_link(main["tg_id"], main["full_name"], main["username"]) if main else f"<code>{MAIN_ADMIN_ID}</code>")
    )
    others = q("SELECT a.tg_id, u.full_name, u.username FROM admins a LEFT JOIN users u ON u.tg_id=a.tg_id")
    if others:
        lines.append("")
        for o in others:
            lines.append(f"• {user_link(o['tg_id'], o['full_name'], o['username'])} — <code>{o['tg_id']}</code>")
    else:
        lines.append("\nДополнительных админов нет.")
    lines.append(
        "\n<i>Выдать или забрать админку может только главный админ:\n"
        "/addadmin @username или ID\n/removeadmin @username или ID</i>"
    )
    await screen(bot, chat_id, message_id, "\n".join(lines), kb([("« Панель", "adm:panel")]))


@admin_r.callback_query(F.data == "adm:admins")
async def cb_admins(cb: CallbackQuery, bot: Bot):
    await cb.answer()
    await admins_screen(bot, cb.message.chat.id, cb.message.message_id)


@admin_r.message(Command("addadmin"))
async def cmd_addadmin(m: Message, command: CommandObject, bot: Bot):
    await safe_delete(m)
    if m.from_user.id != MAIN_ADMIN_ID:
        return await tell(bot, m.chat.id, "⛔ Это может делать только главный админ.")
    uid = parse_target(command.args)
    if uid is None:
        return await tell(bot, m.chat.id, "Использование: <code>/addadmin @username</code> или <code>/addadmin ID</code>")
    ex("INSERT OR IGNORE INTO admins (tg_id) VALUES (?)", (uid,))
    try:
        await bot.set_my_commands(ADMIN_CMDS, scope=BotCommandScopeChat(chat_id=uid))
    except Exception:
        pass
    await tell(bot, m.chat.id, f"✅ <code>{uid}</code> теперь админ.")
    await tell(bot, uid, "🛡 Вам выдали права администратора. Откройте /admin")


@admin_r.message(Command("removeadmin"))
async def cmd_removeadmin(m: Message, command: CommandObject, bot: Bot):
    await safe_delete(m)
    if m.from_user.id != MAIN_ADMIN_ID:
        return await tell(bot, m.chat.id, "⛔ Это может делать только главный админ.")
    uid = parse_target(command.args)
    if uid is None:
        return await tell(bot, m.chat.id, "Использование: <code>/removeadmin @username</code> или <code>/removeadmin ID</code>")
    if uid == MAIN_ADMIN_ID:
        return await tell(bot, m.chat.id, "⚠️ Главного админа убрать нельзя.")
    ex("DELETE FROM admins WHERE tg_id=?", (uid,))
    try:
        await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=uid))
    except Exception:
        pass
    await tell(bot, m.chat.id, f"❌ <code>{uid}</code> больше не админ.")


# ----------------------- рассылка -----------------------
BC_ASK = (
    f"📣 <b>Рассылка</b>\n{LINE}\n"
    "Отправьте сообщение, которое получат все пользователи бота.\n"
    "Можно текст или фото с подписью — оформление сохранится."
)


async def bc_confirm(bot: Bot, state: FSMContext, chat_id: int):
    n = q("SELECT COUNT(*) c FROM users WHERE banned=0", one=True)["c"]
    d = await state.get_data()
    preview = ""
    if d.get("bc_text"):
        preview = f"\n\n<b>Текст:</b>\n{esc(d['bc_text'][:400])}"
    text = f"📣 <b>Подтвердите рассылку</b>\n{LINE}\nПолучателей: <b>{n}</b>{preview}\n\nОтправить?"
    await panel(bot, state, chat_id, text, kb([("📣 Отправить", "adm:bc_send")], [("✖️ Отмена", "adm:panel")]))


@admin_r.callback_query(F.data == "adm:bc")
async def cb_bc(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await cb.answer()
    await state.clear()
    await state.set_state(AdminS.broadcast)
    mid = await screen(bot, cb.message.chat.id, cb.message.message_id, BC_ASK, kb([("« Панель", "adm:panel")]))
    await state.update_data(panel=mid)


@admin_r.message(Command("comment"))
async def cmd_comment(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    await safe_delete(m)
    await state.set_state(AdminS.broadcast)
    if command.args:
        await state.update_data(bc_text=command.args, panel=None)
        return await bc_confirm(bot, state, m.chat.id)
    mid = await screen(bot, m.chat.id, None, BC_ASK, kb([("« Панель", "adm:panel")]))
    await state.update_data(panel=mid)


async def send_one(bot: Bot, uid: int, d: dict) -> bool:
    for _ in range(2):
        try:
            if d.get("bc_text"):
                await bot.send_message(uid, d["bc_text"], parse_mode=None)
            else:
                await bot.copy_message(uid, d["bc_chat"], d["bc_msg"])
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception:
            return False
    return False


@admin_r.callback_query(F.data == "adm:bc_send", AdminS.broadcast)
async def cb_bc_send(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    if not (d.get("bc_text") or d.get("bc_msg")):
        return await cb.answer("Сначала отправьте сообщение для рассылки", show_alert=True)
    await cb.answer()
    ids = [r["tg_id"] for r in q("SELECT tg_id FROM users WHERE banned=0")]
    await screen(bot, cb.message.chat.id, cb.message.message_id, f"📣 Идёт рассылка… 0/{len(ids)}")
    sent = failed = 0
    for i, uid in enumerate(ids, 1):
        if await send_one(bot, uid, d):
            sent += 1
        else:
            failed += 1
        if i % 25 == 0:
            try:
                await bot.edit_message_text(f"📣 Идёт рассылка… {i}/{len(ids)}", chat_id=cb.message.chat.id, message_id=cb.message.message_id)
            except Exception:
                pass
        await asyncio.sleep(0.05)
    await state.clear()
    text = f"✅ <b>Рассылка завершена</b>\n{LINE}\nДоставлено: <b>{sent}</b>\nНе доставлено: <b>{failed}</b>"
    await screen(bot, cb.message.chat.id, cb.message.message_id, text, kb([("« Панель", "adm:panel")]))


# ----------------------- ответы админа в состояниях (в конце!) -----------------------
@admin_r.message(AdminS.reject, F.text)
async def st_reject_comment(m: Message, state: FSMContext, bot: Bot):
    comment = m.text.strip()[:300]
    await safe_delete(m)
    await do_reject(bot, state, m.chat.id, m.from_user.id, comment)


@admin_r.message(AdminS.hist, F.text)
async def st_hist(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await safe_delete(m)
    uid = parse_target(m.text)
    if uid is None:
        text = (
            f"🔍 <b>История заявок</b>\n{LINE}\nОтправьте <b>@username</b> или Telegram ID пользователя."
            "\n\n⚠️ Пользователь не найден (он должен был запускать бота)."
        )
        mid = await screen(bot, m.chat.id, d.get("panel"), text, kb([("« Панель", "adm:panel")]))
        return await state.update_data(panel=mid)
    await state.clear()
    await list_screen(bot, m.chat.id, d.get("panel"), f"u{uid}", 0)


@admin_r.message(AdminS.broadcast)
async def st_broadcast(m: Message, state: FSMContext, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    await state.update_data(bc_chat=m.chat.id, bc_msg=m.message_id, bc_text=None)
    await bc_confirm(bot, state, m.chat.id)


# =====================================================================
#                   ВСЁ ОСТАЛЬНОЕ В ЛИЧКЕ — ПОКАЗЫВАЕМ МЕНЮ
# =====================================================================
@fallback_r.message(StateFilter(None), F.chat.type == "private")
async def fallback(m: Message, bot: Bot):
    await safe_delete(m)
    await screen(bot, m.chat.id, None, WELCOME, main_menu(m.from_user.id), banner_media())


# =====================================================================
#                                ЗАПУСК
# =====================================================================
async def health(_):
    return web.Response(text="ok")


async def main():
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher()
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(user_r)
    dp.include_router(admin_r)
    dp.include_router(fallback_r)

    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_my_commands(USER_CMDS)
    admin_ids = {MAIN_ADMIN_ID} | {r["tg_id"] for r in q("SELECT tg_id FROM admins")}
    for aid in admin_ids:
        try:
            await bot.set_my_commands(ADMIN_CMDS, scope=BotCommandScopeChat(chat_id=aid))
        except Exception:
            pass

    # Мини веб-сервер, чтобы хостинг видел открытый порт
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
