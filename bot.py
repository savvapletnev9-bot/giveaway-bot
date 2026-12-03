"""
Бот-розыгрыш «Последний написавший побеждает».

Как работает:
  • Ты запускаешь розыгрыш кнопкой в личке с ботом.
  • Каждый, кто пишет в чат, становится лидером. Бот отвечает на его сообщение:
        🔄 Перебито!
        Новый лидер: @user. До конца: 3 мин.
    и таймер начинается заново.
  • Если за время таймера никто не перебил лидера, он побеждает.
    Бот объявляет его в чате и присылает тебе в личку юз, ID и приз.
"""

import asyncio
import copy
import html
import json
import logging
import os
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# ================== НАСТРОЙКИ ==================
# Токен от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН")
# Твой Telegram ID (узнать: @userinfobot). Можно несколько через запятую.
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()}
# Файл, где хранятся настройки и история победителей
# (на хостинге Amvera папка /data не стирается при перезапуске)
DATA_FILE = os.getenv("DATA_FILE") or ("/data/giveaway_data.json" if os.path.isdir("/data") else "giveaway_data.json")
# ===============================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("giveaway")

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}

DEFAULT_SETTINGS = {
    "chat_id": None,
    "chat_title": None,
    "prize": "NFT подарок",
    "duration": 180,  # секунд (3 минуты)
    "history": [],
}


def load_settings() -> dict:
    data = copy.deepcopy(DEFAULT_SETTINGS)
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return data


def save_settings() -> None:
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)


settings = load_settings()


class Game:
    active = False
    leader_id: int | None = None
    leader_username: str | None = None
    leader_name: str | None = None
    deadline: float | None = None  # когда истечёт таймер (time.time())


game = Game()
lock = asyncio.Lock()


class Form(StatesGroup):
    prize = State()
    timer = State()


# ---------- вспомогательные функции ----------

def esc(text: str) -> str:
    return html.escape(text or "")


def fmt_duration(sec: int) -> str:
    if sec % 60 == 0:
        return f"{sec // 60} мин."
    if sec > 60:
        return f"{sec // 60} мин. {sec % 60} сек."
    return f"{sec} сек."


def mention(user_id: int, username: str | None, name: str | None) -> str:
    if username:
        return f"@{esc(username)}"
    return f'<a href="tg://user?id={user_id}">{esc(name or "Участник")}</a>'


def leader_mention() -> str:
    return mention(game.leader_id, game.leader_username, game.leader_name)


def is_admin(user_id: int | None) -> bool:
    return user_id in ADMIN_IDS


async def safe_send(bot: Bot, chat_id: int, text: str, retry: bool = True, **kwargs):
    """Отправка с обработкой флуд-лимита Telegram."""
    try:
        return await bot.send_message(chat_id, text, **kwargs)
    except TelegramRetryAfter as e:
        if retry:
            await asyncio.sleep(e.retry_after + 1)
            return await safe_send(bot, chat_id, text, retry=False, **kwargs)
        log.warning("Флуд-лимит, сообщение не отправлено")
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        log.warning("Не удалось отправить в %s: %s", chat_id, e)


# ---------- меню ----------

def menu_text() -> str:
    status = "🟢 Идёт" if game.active else "⚪ Не запущен"
    chat = esc(settings["chat_title"]) if settings["chat_id"] else "❌ не привязан"
    lines = [
        "<b>🎁 Панель розыгрыша</b>",
        "",
        f"Статус: <b>{status}</b>",
        f"Чат: <b>{chat}</b>",
        f"Приз: <b>{esc(settings['prize'])}</b>",
        f"Таймер: <b>{fmt_duration(settings['duration'])}</b>",
    ]
    if game.active:
        if game.leader_id:
            left = max(0, int(game.deadline - time.time()))
            lines.append(f"Лидер: {leader_mention()} (осталось {left} сек.)")
        else:
            lines.append("Лидер: пока никто не написал")
    return "\n".join(lines)


def menu_kb() -> InlineKeyboardMarkup:
    rows = []
    if game.active:
        rows.append([InlineKeyboardButton(text="🏁 Завершить сейчас (победит лидер)", callback_data="finish")])
        rows.append([InlineKeyboardButton(text="⛔ Отменить без победителя", callback_data="stop")])
    else:
        rows.append([InlineKeyboardButton(text="🚀 Запустить розыгрыш", callback_data="start")])
    rows.append([
        InlineKeyboardButton(text="🏆 Приз", callback_data="prize"),
        InlineKeyboardButton(text="⏱ Таймер", callback_data="timer"),
    ])
    rows.append([
        InlineKeyboardButton(text="💬 Чат", callback_data="chat"),
        InlineKeyboardButton(text="📜 Победители", callback_data="history"),
    ])
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]])


async def edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup):
    try:
        await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass  # "message is not modified"


# ---------- логика игры ----------

async def finish_game(bot: Bot, cancelled: bool = False):
    async with lock:
        if not game.active:
            return
        game.active = False
        game.deadline = None
        winner = (game.leader_id, game.leader_username, game.leader_name)
        game.leader_id = game.leader_username = game.leader_name = None

    chat_id = settings["chat_id"]
    prize = esc(settings["prize"])
    win_id, win_username, win_name = winner

    if cancelled:
        await safe_send(bot, chat_id, "⛔ Розыгрыш отменён администратором.")
        for admin in ADMIN_IDS:
            await safe_send(bot, admin, "⛔ Розыгрыш отменён.\n\n" + menu_text(), reply_markup=menu_kb())
        return

    if not win_id:
        await safe_send(bot, chat_id, "⌛ Розыгрыш завершён — никто не принял участие.")
        for admin in ADMIN_IDS:
            await safe_send(bot, admin, "⌛ Розыгрыш завершён без участников.\n\n" + menu_text(), reply_markup=menu_kb())
        return

    m = mention(win_id, win_username, win_name)
    settings["history"].append({
        "id": win_id,
        "username": win_username,
        "name": win_name,
        "prize": settings["prize"],
        "date": datetime.now().strftime("%d.%m.%Y %H:%M"),
    })
    save_settings()

    await safe_send(
        bot, chat_id,
        f"🏆 <b>Время вышло!</b>\n\nПобедитель: {m}\nПриз: <b>{prize}</b>\n\nПоздравляем! 🎉",
    )
    admin_text = (
        "🏆 <b>Розыгрыш завершён!</b>\n\n"
        f"Победитель: {m}\n"
        f"Юзернейм: {('@' + esc(win_username)) if win_username else 'нет'}\n"
        f"Имя: {esc(win_name)}\n"
        f"ID: <code>{win_id}</code>\n"
        f"Выиграл: <b>{prize}</b>"
    )
    for admin in ADMIN_IDS:
        await safe_send(bot, admin, admin_text, reply_markup=menu_kb())


async def watcher(bot: Bot):
    """Каждую секунду проверяет, не истёк ли таймер."""
    while True:
        await asyncio.sleep(1)
        try:
            if game.active and game.deadline and time.time() >= game.deadline:
                await finish_game(bot)
        except Exception:
            log.exception("Ошибка в таймере")


# ---------- роутер ----------

router = Router()


# ===== Личка с админом =====

@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
@router.message(Command("menu"), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        await m.answer("Этот бот управляет розыгрышем. Меню доступно только администратору.")
        return
    await state.clear()
    await m.answer(menu_text(), reply_markup=menu_kb(), disable_web_page_preview=True)


@router.callback_query()
async def on_callback(cb: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    action = cb.data

    if action in ("refresh", "back"):
        await state.clear()
        await edit(cb, menu_text(), menu_kb())

    elif action == "start":
        if not settings["chat_id"]:
            await cb.answer("Сначала привяжи чат (кнопка «💬 Чат»)", show_alert=True)
            return
        if game.active:
            await cb.answer("Розыгрыш уже идёт", show_alert=True)
            return
        async with lock:
            game.active = True
            game.leader_id = game.leader_username = game.leader_name = None
            game.deadline = None  # таймер стартует с первого сообщения
        await safe_send(
            bot, settings["chat_id"],
            f"🎁 <b>Розыгрыш начался!</b>\n\n"
            f"Приз: <b>{esc(settings['prize'])}</b>\n\n"
            f"Пиши в чат — станешь лидером. Если тебя не перебьют за "
            f"<b>{fmt_duration(settings['duration'])}</b>, приз твой! 🔥",
        )
        await edit(cb, menu_text(), menu_kb())

    elif action == "finish":
        await finish_game(bot)
        await edit(cb, menu_text(), menu_kb())

    elif action == "stop":
        await finish_game(bot, cancelled=True)
        await edit(cb, menu_text(), menu_kb())

    elif action == "prize":
        await state.set_state(Form.prize)
        await edit(cb, f"🏆 Текущий приз: <b>{esc(settings['prize'])}</b>\n\n"
                       "Отправь новое название приза одним сообщением.", back_kb())

    elif action == "timer":
        await state.set_state(Form.timer)
        await edit(cb, f"⏱ Сейчас: <b>{fmt_duration(settings['duration'])}</b>\n\n"
                       "Отправь новое время:\n"
                       "• <code>3</code> — 3 минуты\n"
                       "• <code>90с</code> — 90 секунд", back_kb())

    elif action == "chat":
        cur = esc(settings["chat_title"]) if settings["chat_id"] else "не привязан"
        await edit(cb, f"💬 Текущий чат: <b>{cur}</b>\n\n"
                       "Как привязать чат:\n"
                       "1. Добавь бота в чат.\n"
                       "2. Сделай его администратором.\n"
                       "3. Напиши в чате команду <code>/bind</code>.", back_kb())

    elif action == "history":
        hist = settings["history"][-10:]
        if not hist:
            text = "📜 Победителей пока нет."
        else:
            lines = ["📜 <b>Последние победители:</b>", ""]
            for h in reversed(hist):
                lines.append(f"• {h['date']} — {mention(h['id'], h['username'], h['name'])} — {esc(h['prize'])}")
            text = "\n".join(lines)
        await edit(cb, text, back_kb())

    await cb.answer()


@router.message(StateFilter(Form.prize), F.chat.type == ChatType.PRIVATE, F.text)
async def set_prize(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    settings["prize"] = m.text.strip()[:200]
    save_settings()
    await state.clear()
    await m.answer("✅ Приз сохранён.\n\n" + menu_text(), reply_markup=menu_kb())


@router.message(StateFilter(Form.timer), F.chat.type == ChatType.PRIVATE, F.text)
async def set_timer(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    raw = m.text.strip().lower().replace(" ", "")
    try:
        if raw.endswith(("с", "s", "сек")):
            sec = int(raw.rstrip("секs"))
        else:
            sec = int(float(raw.replace(",", ".").rstrip("мин")) * 60)
    except ValueError:
        await m.answer("Не понял. Напиши, например, <code>3</code> или <code>90с</code>.")
        return
    if not 10 <= sec <= 86400:
        await m.answer("Время должно быть от 10 секунд до 24 часов.")
        return
    settings["duration"] = sec
    save_settings()
    await state.clear()
    await m.answer("✅ Таймер сохранён.\n\n" + menu_text(), reply_markup=menu_kb())


# ===== Группа =====

@router.message(Command("bind"), F.chat.type.in_(GROUP_TYPES))
async def cmd_bind(m: Message, bot: Bot):
    if not m.from_user or not is_admin(m.from_user.id):
        return
    settings["chat_id"] = m.chat.id
    settings["chat_title"] = m.chat.title
    save_settings()
    try:
        await m.delete()
    except TelegramBadRequest:
        pass
    for admin in ADMIN_IDS:
        await safe_send(bot, admin, f"✅ Чат <b>{esc(m.chat.title)}</b> привязан.\n\n" + menu_text(),
                        reply_markup=menu_kb())


@router.message(F.chat.type.in_(GROUP_TYPES))
async def on_group_message(m: Message):
    if not game.active or m.chat.id != settings["chat_id"]:
        return
    u = m.from_user
    # пропускаем ботов, анонимных админов, посты каналов, самих админов розыгрыша
    if u is None or u.is_bot or m.sender_chat or is_admin(u.id):
        return
    # пропускаем служебные сообщения (вход/выход, закрепы и т.п.)
    if m.new_chat_members or m.left_chat_member or m.pinned_message:
        return

    async with lock:
        if not game.active:
            return
        same_leader = game.leader_id == u.id
        game.leader_id = u.id
        game.leader_username = u.username
        game.leader_name = u.full_name
        game.deadline = time.time() + settings["duration"]

    # если лидер пишет снова — таймер просто обновляется, без лишнего спама
    if same_leader:
        return

    text = (
        "🔄 <b>Перебито!</b>\n\n"
        f"Новый лидер: {leader_mention()}. До конца: <b>{fmt_duration(settings['duration'])}</b>"
    )
    try:
        await m.reply(text, disable_web_page_preview=True)
    except TelegramRetryAfter as e:
        # Telegram ограничивает ~20 сообщений в минуту в группе.
        # Лидер всё равно засчитан, просто без ответа.
        log.warning("Флуд-лимит в группе, пропускаю ответ (%s сек.)", e.retry_after)
    except TelegramBadRequest as e:
        log.warning("Не удалось ответить: %s", e)


# ---------- запуск ----------

async def main():
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.create_task(watcher(bot))
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Бот запущен")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
