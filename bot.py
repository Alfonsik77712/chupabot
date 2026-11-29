import asyncio
import logging
import os
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = "9199283185:AAFIFq6QDd0Umo4CqFNepMqY_jUolaB2UXw"
MAIN_ADMIN_ID = 6210475048  # ВСТАВЬ_СВОЙ_TG_ID
DB_PATH = os.getenv("DB_PATH", "bot.db")
PAGE_SIZE = 10

router = Router()

USER_CMDS = [
    BotCommand(command="start", description="Запуск бота"),
    BotCommand(command="apply", description="Подать заявку"),
    BotCommand(command="cancel", description="Отменить заполнение"),
    BotCommand(command="myapplications", description="Мои заявки"),
]
ADMIN_CMDS = USER_CMDS + [
    BotCommand(command="applications", description="Список заявок"),
    BotCommand(command="history", description="История заявок по юзернейму"),
    BotCommand(command="ban", description="Заблокировать пользователя"),
    BotCommand(command="unban", description="Разблокировать"),
    BotCommand(command="comment", description="Рассылка всем"),
    BotCommand(command="addadmin", description="Выдать админку"),
    BotCommand(command="removeadmin", description="Забрать админку"),
]


# ---------------------------- БАЗА ДАННЫХ ----------------------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                tg_id INTEGER PRIMARY KEY,
                username TEXT,
                banned INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS admins (
                tg_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER,
                username TEXT,
                nick TEXT,
                promo_enter_file_id TEXT,
                promo_play_file_id TEXT,
                status TEXT DEFAULT 'unchecked',
                checked_by INTEGER,
                created_at TEXT
            );
            """
        )


def upsert_user(m: Message):
    with db() as c:
        c.execute(
            "INSERT INTO users (tg_id, username) VALUES (?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username",
            (m.from_user.id, (m.from_user.username or "").lower()),
        )


def is_banned(tg_id: int) -> bool:
    with db() as c:
        r = c.execute("SELECT banned FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return bool(r and r["banned"])


def is_admin(tg_id: int) -> bool:
    if tg_id == MAIN_ADMIN_ID:
        return True
    with db() as c:
        return c.execute("SELECT 1 FROM admins WHERE tg_id=?", (tg_id,)).fetchone() is not None


def status_text(status: str) -> str:
    return "✅ Проверена" if status == "checked" else "⏳ Не проверена"


def clean_username(raw: str) -> str:
    return raw.strip().lstrip("@").lower()


# ---------------------------- ФОРМА ЗАЯВКИ ----------------------------
class Form(StatesGroup):
    nick = State()
    promo_enter = State()
    promo_play = State()


@router.message(CommandStart())
@router.message(Command("apply"))
async def start(m: Message, state: FSMContext):
    upsert_user(m)
    if is_banned(m.from_user.id):
        return await m.answer("⛔ Вы заблокированы в этом боте.")
    await state.clear()
    await state.set_state(Form.nick)
    await m.answer("Привет! Давайте заполним заявку.\n\nВаш ник?")


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Заполнение отменено. Чтобы начать заново — /start")


@router.message(Form.nick, F.text)
async def got_nick(m: Message, state: FSMContext):
    if is_banned(m.from_user.id):
        return
    await state.update_data(nick=m.text.strip())
    await state.set_state(Form.promo_enter)
    await m.answer("Отправьте скриншот ввода промокода с /c 060📸")


@router.message(Form.promo_enter, F.photo)
async def got_promo_enter(m: Message, state: FSMContext):
    await state.update_data(promo_enter=m.photo[-1].file_id)
    await state.set_state(Form.promo_play)
    await m.answer("Теперь отправьте скриншот отыгрыша промокода c /c 060📸")


@router.message(Form.promo_play, F.photo)
async def got_promo_play(m: Message, state: FSMContext):
    data = await state.get_data()
    with db() as c:
        cur = c.execute(
            "INSERT INTO applications (tg_id, username, nick, promo_enter_file_id, "
            "promo_play_file_id, created_at) VALUES (?,?,?,?,?,?)",
            (
                m.from_user.id,
                (m.from_user.username or "").lower(),
                data["nick"],
                data["promo_enter"],
                m.photo[-1].file_id,
                datetime.now().strftime("%d.%m.%Y %H:%M"),
            ),
        )
        app_id = cur.lastrowid
    await state.clear()
    await m.answer(f"✅ Заявка #{app_id} отправлена! Статус: ⏳ Не проверена.\nПосмотреть свои заявки: /myapplications")


@router.message(Form.promo_enter)
@router.message(Form.promo_play)
async def need_photo(m: Message):
    await m.answer("Пожалуйста, отправьте именно скриншот (фото) c /c 060.")


@router.message(Command("myapplications"))
async def my_applications(m: Message):
    upsert_user(m)
    with db() as c:
        rows = c.execute(
            "SELECT id, nick, status, created_at FROM applications WHERE tg_id=? ORDER BY id DESC",
            (m.from_user.id,),
        ).fetchall()
    if not rows:
        return await m.answer("У вас пока нет заявок. Подать: /start")
    text = "Ваши заявки:\n\n" + "\n".join(
        f"#{r['id']} — {r['nick']} — {status_text(r['status'])} ({r['created_at']})" for r in rows
    )
    await m.answer(text)


# ---------------------------- АДМИНКА: ЗАЯВКИ ----------------------------
def applications_kb(page: int):
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
        rows = c.execute(
            "SELECT id, nick, status FROM applications ORDER BY id DESC LIMIT ? OFFSET ?",
            (PAGE_SIZE, page * PAGE_SIZE),
        ).fetchall()
    buttons = [
        [
            InlineKeyboardButton(
                text=f"#{r['id']} {r['nick']} {'✅' if r['status'] == 'checked' else '⏳'}",
                callback_data=f"app:{r['id']}:{page}",
            )
        ]
        for r in rows
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"page:{page - 1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"page:{page + 1}"))
    if nav:
        buttons.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=buttons), total


@router.message(Command("applications"))
async def applications(m: Message):
    if not is_admin(m.from_user.id):
        return
    kb, total = applications_kb(0)
    if total == 0:
        return await m.answer("Заявок пока нет.")
    await m.answer(f"Заявки (всего {total}):", reply_markup=kb)


@router.callback_query(F.data.startswith("page:"))
async def change_page(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    page = int(cb.data.split(":")[1])
    kb, total = applications_kb(page)
    await cb.message.edit_text(f"Заявки (всего {total}):", reply_markup=kb)
    await cb.answer()


def app_card(r) -> str:
    return (
        f"Заявка #{r['id']}\n\n"
        f"Пользователь: @{r['username'] or '—'}\n"
        f"Telegram ID: {r['tg_id']}\n"
        f"Ник: {r['nick']}\n"
        f"Дата подачи: {r['created_at']}\n"
        f"Статус: {status_text(r['status'])}"
    )


@router.callback_query(F.data.startswith("app:"))
async def open_app(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    _, app_id, page = cb.data.split(":")
    with db() as c:
        r = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    if not r:
        return await cb.answer("Заявка не найдена", show_alert=True)
    kb_rows = []
    if r["status"] != "checked":
        kb_rows.append([InlineKeyboardButton(text="✅ Отметить проверенной", callback_data=f"check:{app_id}:{page}")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ К списку", callback_data=f"page:{page}")])
    await cb.message.answer_photo(r["promo_enter_file_id"], caption="Скрин ввода промокода")
    await cb.message.answer_photo(r["promo_play_file_id"], caption="Скрин отыгрыша промокода")
    await cb.message.answer(app_card(r), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await cb.answer()


@router.callback_query(F.data.startswith("check:"))
async def check_app(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    _, app_id, page = cb.data.split(":")
    with db() as c:
        c.execute(
            "UPDATE applications SET status='checked', checked_by=? WHERE id=?",
            (cb.from_user.id, app_id),
        )
        r = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    await cb.message.edit_text(
        app_card(r),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ К списку", callback_data=f"page:{page}")]]
        ),
    )
    try:
        await bot.send_message(r["tg_id"], f"Ваша заявка #{r['id']} проверена ✅")
    except Exception:
        pass
    await cb.answer("Статус изменён")


# ---------------------------- АДМИНКА: ИСТОРИЯ ----------------------------
@router.message(Command("history"))
async def history(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    if not command.args:
        return await m.answer("Использование: /history @username")
    uname = clean_username(command.args)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM applications WHERE username=? ORDER BY id DESC", (uname,)
        ).fetchall()
    if not rows:
        return await m.answer(f"Заявок от @{uname} не найдено.")
    text = f"История заявок @{uname}:\n\n" + "\n".join(
        f"#{r['id']} — {r['nick']} — {status_text(r['status'])} ({r['created_at']})" for r in rows
    )
    await m.answer(text)


# ---------------------------- АДМИНКА: БАН ----------------------------
@router.message(Command("ban"))
async def ban(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    if not command.args:
        return await m.answer("Использование: /ban @username")
    uname = clean_username(command.args)
    with db() as c:
        r = c.execute("SELECT tg_id FROM users WHERE username=?", (uname,)).fetchone()
        if not r:
            return await m.answer("Пользователь не найден (он должен был запускать бота).")
        if r["tg_id"] == MAIN_ADMIN_ID or is_admin(r["tg_id"]):
            return await m.answer("Нельзя забанить админа.")
        c.execute("UPDATE users SET banned=1 WHERE tg_id=?", (r["tg_id"],))
    await m.answer(f"⛔ @{uname} заблокирован.")


@router.message(Command("unban"))
async def unban(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    uname = clean_username(command.args)
    with db() as c:
        c.execute("UPDATE users SET banned=0 WHERE username=?", (uname,))
    await m.answer(f"@{uname} разблокирован.")


# ---------------------------- ГЛАВНЫЙ АДМИН ----------------------------
@router.message(Command("addadmin"))
async def add_admin(m: Message, command: CommandObject, bot: Bot):
    if m.from_user.id != MAIN_ADMIN_ID:
        return
    if not command.args or not command.args.strip().isdigit():
        return await m.answer("Использование: /addadmin <tg_id>")
    with db() as c:
        c.execute("INSERT OR IGNORE INTO admins (tg_id) VALUES (?)", (int(command.args),))
    try:
        await bot.set_my_commands(ADMIN_CMDS, scope=BotCommandScopeChat(chat_id=int(command.args)))
    except Exception:
        pass
    await m.answer(f"✅ {command.args} теперь админ.")


@router.message(Command("removeadmin"))
async def remove_admin(m: Message, command: CommandObject, bot: Bot):
    if m.from_user.id != MAIN_ADMIN_ID:
        return
    if not command.args or not command.args.strip().isdigit():
        return await m.answer("Использование: /removeadmin <tg_id>")
    with db() as c:
        c.execute("DELETE FROM admins WHERE tg_id=?", (int(command.args),))
    try:
        await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=int(command.args)))
    except Exception:
        pass
    await m.answer(f"❌ {command.args} больше не админ.")


# ---------------------------- РАССЫЛКА ----------------------------
@router.message(Command("comment"))
async def comment(m: Message, command: CommandObject, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    if not command.args:
        return await m.answer("Использование: /comment <текст рассылки>")
    with db() as c:
        ids = [r["tg_id"] for r in c.execute("SELECT tg_id FROM users WHERE banned=0")]
    sent = failed = 0
    for uid in ids:
        try:
            await bot.send_message(uid, command.args)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # лимиты Telegram
    await m.answer(f"Рассылка завершена. Доставлено: {sent}, ошибок: {failed}.")


# ---------------------------- ЗАПУСК ----------------------------
async def health(_):
    return web.Response(text="ok")


async def main():
    init_db()
    bot = Bot(BOT_TOKEN)

    await bot.set_my_commands(USER_CMDS)
    await bot.set_my_commands(ADMIN_CMDS, scope=BotCommandScopeChat(chat_id=MAIN_ADMIN_ID))
    with db() as c:
        extra_admins = [r["tg_id"] for r in c.execute("SELECT tg_id FROM admins")]
    for aid in extra_admins:
        try:
            await bot.set_my_commands(ADMIN_CMDS, scope=BotCommandScopeChat(chat_id=aid))
        except Exception:
            pass
    dp = Dispatcher()
    dp.include_router(router)

    # Мини веб-сервер, чтобы Render видел открытый порт
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
