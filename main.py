import asyncio
import calendar
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Dict
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup, TelegramObject
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv


# =========================================================
# НАСТРОЙКИ
# =========================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    raise ValueError(
        "Токен не найден. В файле .env должна быть строка:\n"
        "BOT_TOKEN=твой_токен"
    )

DB_NAME = os.getenv("DB_PATH", "tracker.db")
TIMEZONE = ZoneInfo("Europe/Berlin")
OWNER_ID = 8346080013

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# =========================================================
# ГЛАВНОЕ МЕНЮ
# =========================================================

CREATE_TRACKER = "➕ Создать трекер"
MY_TRACKERS = "📋 Мои трекеры"

MAIN_MENU_TEXTS = {CREATE_TRACKER, MY_TRACKERS}



# =========================================================
# ДОСТУП ТОЛЬКО ДЛЯ ВЛАДЕЛЬЦА
# =========================================================

class OwnerOnlyMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        telegram_user = data.get("event_from_user")

        if telegram_user and telegram_user.id != OWNER_ID:
            if isinstance(event, Message):
                await event.answer(
                    "🔒 Этот бот пока находится в разработке.\n"
                    "Доступ разрешён только владельцу."
                )
            elif isinstance(event, CallbackQuery):
                await event.answer(
                    "🔒 У вас нет доступа к этому боту.",
                    show_alert=True,
                )
            return None

        return await handler(event, data)


dp.message.outer_middleware(OwnerOnlyMiddleware())
dp.callback_query.outer_middleware(OwnerOnlyMiddleware())


main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=CREATE_TRACKER)],
        [KeyboardButton(text=MY_TRACKERS)],
    ],
    resize_keyboard=True,
)


# =========================================================
# СОСТОЯНИЯ
# =========================================================

class CreateTrackerState(StatesGroup):
    waiting_for_name = State()


class CreateOptionState(StatesGroup):
    waiting_for_name = State()


class ManualDateState(StatesGroup):
    waiting_for_date = State()


# =========================================================
# БАЗА ДАННЫХ
# =========================================================

def db() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_NAME)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_database() -> None:
    with db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                first_name TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS trackers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                is_pinned INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS tracker_options (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tracker_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (tracker_id) REFERENCES trackers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tracker_id INTEGER NOT NULL,
                option_id INTEGER NOT NULL,
                event_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (tracker_id) REFERENCES trackers(id) ON DELETE CASCADE,
                FOREIGN KEY (option_id) REFERENCES tracker_options(id) ON DELETE CASCADE,
                UNIQUE (tracker_id, event_date)
            );

            CREATE INDEX IF NOT EXISTS idx_trackers_user
            ON trackers(user_id);

            CREATE INDEX IF NOT EXISTS idx_options_tracker
            ON tracker_options(tracker_id);

            CREATE INDEX IF NOT EXISTS idx_events_tracker_date
            ON events(tracker_id, event_date);
            """
        )

        # Миграция для старой базы, если поля is_pinned ещё нет
        columns = connection.execute("PRAGMA table_info(trackers)").fetchall()
        column_names = {row["name"] for row in columns}

        if "is_pinned" not in column_names:
            connection.execute(
                "ALTER TABLE trackers ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0"
            )


def berlin_today() -> date:
    return datetime.now(TIMEZONE).date()


def get_user_id(telegram_user) -> int:
    with db() as connection:
        connection.execute(
            """
            INSERT INTO users (telegram_user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(telegram_user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
            """,
            (
                telegram_user.id,
                telegram_user.username,
                telegram_user.first_name,
            ),
        )

        row = connection.execute(
            "SELECT id FROM users WHERE telegram_user_id = ?",
            (telegram_user.id,),
        ).fetchone()

        return int(row["id"])


def create_tracker(user_id: int, name: str) -> int:
    with db() as connection:
        cursor = connection.execute(
            "INSERT INTO trackers (user_id, name) VALUES (?, ?)",
            (user_id, name),
        )
        return int(cursor.lastrowid)


def get_trackers(user_id: int):
    with db() as connection:
        return connection.execute(
            """
            SELECT id, name, is_pinned
            FROM trackers
            WHERE user_id = ?
            ORDER BY is_pinned DESC, id DESC
            """,
            (user_id,),
        ).fetchall()


def get_tracker(user_id: int, tracker_id: int):
    with db() as connection:
        return connection.execute(
            """
            SELECT id, name, is_pinned
            FROM trackers
            WHERE id = ? AND user_id = ?
            """,
            (tracker_id, user_id),
        ).fetchone()


def delete_tracker(user_id: int, tracker_id: int) -> bool:
    with db() as connection:
        tracker = connection.execute(
            "SELECT id FROM trackers WHERE id = ? AND user_id = ?",
            (tracker_id, user_id),
        ).fetchone()

        if not tracker:
            return False

        connection.execute(
            "DELETE FROM trackers WHERE id = ?",
            (tracker_id,),
        )
        return True


def toggle_pin(user_id: int, tracker_id: int) -> bool:
    with db() as connection:
        tracker = connection.execute(
            """
            SELECT is_pinned
            FROM trackers
            WHERE id = ? AND user_id = ?
            """,
            (tracker_id, user_id),
        ).fetchone()

        if not tracker:
            return False

        new_value = 0 if int(tracker["is_pinned"]) else 1

        connection.execute(
            "UPDATE trackers SET is_pinned = ? WHERE id = ?",
            (new_value, tracker_id),
        )
        return True


def add_option(user_id: int, tracker_id: int, name: str) -> bool:
    if not get_tracker(user_id, tracker_id):
        return False

    with db() as connection:
        connection.execute(
            """
            INSERT INTO tracker_options (tracker_id, name)
            VALUES (?, ?)
            """,
            (tracker_id, name),
        )
        return True


def get_options(user_id: int, tracker_id: int):
    if not get_tracker(user_id, tracker_id):
        return []

    with db() as connection:
        return connection.execute(
            """
            SELECT id, name
            FROM tracker_options
            WHERE tracker_id = ?
            ORDER BY id
            """,
            (tracker_id,),
        ).fetchall()


def get_option(user_id: int, option_id: int):
    with db() as connection:
        return connection.execute(
            """
            SELECT
                tracker_options.id,
                tracker_options.name,
                tracker_options.tracker_id
            FROM tracker_options
            JOIN trackers ON trackers.id = tracker_options.tracker_id
            WHERE tracker_options.id = ? AND trackers.user_id = ?
            """,
            (option_id, user_id),
        ).fetchone()


def set_event(user_id: int, option_id: int, event_date: date) -> bool:
    option = get_option(user_id, option_id)

    if not option:
        return False

    with db() as connection:
        connection.execute(
            """
            INSERT INTO events (tracker_id, option_id, event_date)
            VALUES (?, ?, ?)
            ON CONFLICT(tracker_id, event_date) DO UPDATE SET
                option_id = excluded.option_id,
                created_at = CURRENT_TIMESTAMP
            """,
            (
                option["tracker_id"],
                option_id,
                event_date.isoformat(),
            ),
        )
        return True


def get_event(user_id: int, tracker_id: int, event_date: date):
    if not get_tracker(user_id, tracker_id):
        return None

    with db() as connection:
        return connection.execute(
            """
            SELECT
                events.id,
                events.event_date,
                tracker_options.name AS option_name
            FROM events
            JOIN tracker_options ON tracker_options.id = events.option_id
            WHERE events.tracker_id = ? AND events.event_date = ?
            """,
            (tracker_id, event_date.isoformat()),
        ).fetchone()


def delete_event(user_id: int, event_id: int) -> bool:
    with db() as connection:
        event = connection.execute(
            """
            SELECT events.id
            FROM events
            JOIN trackers ON trackers.id = events.tracker_id
            WHERE events.id = ? AND trackers.user_id = ?
            """,
            (event_id, user_id),
        ).fetchone()

        if not event:
            return False

        connection.execute(
            "DELETE FROM events WHERE id = ?",
            (event_id,),
        )
        return True


def get_month_events(user_id: int, tracker_id: int, year: int, month: int):
    if not get_tracker(user_id, tracker_id):
        return []

    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    with db() as connection:
        return connection.execute(
            """
            SELECT
                events.id,
                events.event_date,
                tracker_options.name AS option_name
            FROM events
            JOIN tracker_options ON tracker_options.id = events.option_id
            WHERE events.tracker_id = ?
              AND events.event_date >= ?
              AND events.event_date < ?
            ORDER BY events.event_date
            """,
            (tracker_id, start.isoformat(), end.isoformat()),
        ).fetchall()


# =========================================================
# КЛАВИАТУРЫ
# =========================================================

def trackers_keyboard(trackers):
    builder = InlineKeyboardBuilder()

    for tracker in trackers:
        icon = "⭐" if int(tracker["is_pinned"]) else "📁"
        builder.button(
            text=f"{icon} {tracker['name']}",
            callback_data=f"open_tracker:{tracker['id']}",
        )

    builder.adjust(1)
    return builder.as_markup()


def tracker_keyboard(options, tracker_id: int):
    builder = InlineKeyboardBuilder()

    for option in options:
        builder.button(
            text=option["name"],
            callback_data=f"quick_mark:{option['id']}",
        )

    builder.adjust(2)

    builder.button(
        text="⚙️ Настройки трекера",
        callback_data=f"tracker_settings:{tracker_id}",
    )
    builder.button(
        text="◀️ К списку трекеров",
        callback_data="back_to_trackers",
    )

    builder.adjust(2, 1, 1)
    return builder.as_markup()


def tracker_settings_keyboard(tracker_id: int, is_pinned: int):
    builder = InlineKeyboardBuilder()

    builder.button(
        text="➕ Добавить кнопку",
        callback_data=f"add_option:{tracker_id}",
    )
    builder.button(
        text="📅 Поставить отметку на дату",
        callback_data=f"choose_option_for_date:{tracker_id}",
    )
    builder.button(
        text="🗓 Календарь",
        callback_data=f"calendar:{tracker_id}",
    )
    builder.button(
        text="☆ Открепить" if is_pinned else "⭐ Закрепить",
        callback_data=f"toggle_pin:{tracker_id}",
    )
    builder.button(
        text="🗑 Удалить трекер",
        callback_data=f"delete_tracker_confirm:{tracker_id}",
    )
    builder.button(
        text="◀️ Назад",
        callback_data=f"open_tracker:{tracker_id}",
    )

    builder.adjust(1)
    return builder.as_markup()


def option_picker_keyboard(options, tracker_id: int):
    builder = InlineKeyboardBuilder()

    for option in options:
        builder.button(
            text=option["name"],
            callback_data=f"pick_option_for_date:{option['id']}",
        )

    builder.button(
        text="◀️ Назад",
        callback_data=f"tracker_settings:{tracker_id}",
    )

    builder.adjust(2, 1)
    return builder.as_markup()


def date_picker_keyboard(option_id: int, tracker_id: int):
    builder = InlineKeyboardBuilder()

    builder.button(
        text="Сегодня",
        callback_data=f"save_date:{option_id}:today",
    )
    builder.button(
        text="Вчера",
        callback_data=f"save_date:{option_id}:yesterday",
    )
    builder.button(
        text="Завтра",
        callback_data=f"save_date:{option_id}:tomorrow",
    )
    builder.button(
        text="Ввести дату вручную",
        callback_data=f"manual_date:{option_id}:{tracker_id}",
    )
    builder.button(
        text="◀️ Назад",
        callback_data=f"choose_option_for_date:{tracker_id}",
    )

    builder.adjust(3, 1, 1)
    return builder.as_markup()


def delete_tracker_keyboard(tracker_id: int):
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Да, удалить",
        callback_data=f"delete_tracker_yes:{tracker_id}",
    )
    builder.button(
        text="❌ Нет",
        callback_data=f"tracker_settings:{tracker_id}",
    )
    builder.adjust(1)
    return builder.as_markup()


def calendar_keyboard(tracker_id: int, year: int, month: int):
    builder = InlineKeyboardBuilder()

    previous = date(year, month, 1) - timedelta(days=1)
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    builder.button(
        text="◀️ Предыдущий месяц",
        callback_data=f"calendar_month:{tracker_id}:{previous.year}:{previous.month}",
    )
    builder.button(
        text="Следующий месяц ▶️",
        callback_data=f"calendar_month:{tracker_id}:{next_month.year}:{next_month.month}",
    )
    builder.button(
        text="✏️ Изменить отметки",
        callback_data=f"edit_events:{tracker_id}:{year}:{month}",
    )
    builder.button(
        text="◀️ Назад в настройки",
        callback_data=f"tracker_settings:{tracker_id}",
    )

    builder.adjust(2, 1, 1)
    return builder.as_markup()


def event_list_keyboard(events, tracker_id: int, year: int, month: int):
    builder = InlineKeyboardBuilder()

    for event in events:
        display_date = date.fromisoformat(event["event_date"]).strftime("%d.%m.%Y")
        builder.button(
            text=f"{display_date} — {event['option_name']}",
            callback_data=f"edit_event:{event['id']}:{tracker_id}",
        )

    builder.button(
        text="◀️ Назад к календарю",
        callback_data=f"calendar_month:{tracker_id}:{year}:{month}",
    )

    builder.adjust(1)
    return builder.as_markup()


def edit_event_keyboard(event_id: int, tracker_id: int):
    builder = InlineKeyboardBuilder()

    builder.button(
        text="🔄 Изменить",
        callback_data=f"change_event:{event_id}:{tracker_id}",
    )
    builder.button(
        text="🗑 Удалить",
        callback_data=f"delete_event:{event_id}:{tracker_id}",
    )
    builder.button(
        text="◀️ Назад",
        callback_data=f"calendar:{tracker_id}",
    )

    builder.adjust(1)
    return builder.as_markup()


def change_event_options_keyboard(options, event_id: int, tracker_id: int):
    builder = InlineKeyboardBuilder()

    for option in options:
        builder.button(
            text=option["name"],
            callback_data=f"replace_event:{event_id}:{option['id']}:{tracker_id}",
        )

    builder.button(
        text="◀️ Назад",
        callback_data=f"edit_event:{event_id}:{tracker_id}",
    )

    builder.adjust(2, 1)
    return builder.as_markup()


# =========================================================
# ТЕКСТОВЫЕ ЭКРАНЫ
# =========================================================

def tracker_screen(user_id: int, tracker_id: int):
    tracker = get_tracker(user_id, tracker_id)

    if not tracker:
        return None, None

    options = get_options(user_id, tracker_id)

    text = f"📁 Трекер: {tracker['name']}\n\n"

    if options:
        text += "Нажми нужную кнопку, чтобы отметить сегодняшний день."
    else:
        text += (
            "В этом трекере пока нет кнопок.\n"
            "Открой настройки и добавь первую."
        )

    return text, tracker_keyboard(options, tracker_id)


def calendar_text(user_id: int, tracker_id: int, year: int, month: int) -> str:
    tracker = get_tracker(user_id, tracker_id)
    events = get_month_events(user_id, tracker_id, year, month)

    text = (
        f"🗓 Календарь\n\n"
        f"Трекер: {tracker['name']}\n"
        f"Месяц: {month:02d}.{year}\n\n"
    )

    if not events:
        return text + "Отметок пока нет."

    counts = {}

    for event in events:
        display_date = date.fromisoformat(event["event_date"]).strftime("%d.%m.%Y")
        option_name = event["option_name"]
        text += f"{display_date} — {option_name}\n"
        counts[option_name] = counts.get(option_name, 0) + 1

    text += "\nИтого:\n"

    for option_name, total in counts.items():
        text += f"• {option_name} — {total}\n"

    return text


# =========================================================
# /START И ГЛАВНОЕ МЕНЮ
# =========================================================

@dp.message(CommandStart())
async def start_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    get_user_id(message.from_user)

    await message.answer(
        "Добро пожаловать в Smart Tracker!",
        reply_markup=main_keyboard,
    )


@dp.message(StateFilter("*"), F.text.in_(MAIN_MENU_TEXTS))
async def main_menu_handler(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = get_user_id(message.from_user)

    if message.text == CREATE_TRACKER:
        await state.set_state(CreateTrackerState.waiting_for_name)
        await message.answer("Напиши название нового трекера.")
        return

    trackers = get_trackers(user_id)

    if not trackers:
        await message.answer("У тебя пока нет трекеров.")
        return

    await message.answer(
        "Выбери трекер:",
        reply_markup=trackers_keyboard(trackers),
    )


# =========================================================
# СОЗДАНИЕ ТРЕКЕРА
# =========================================================

@dp.message(CreateTrackerState.waiting_for_name)
async def finish_create_tracker(message: Message, state: FSMContext) -> None:
    name = message.text.strip() if message.text else ""

    if not name:
        await message.answer("Название не должно быть пустым.")
        return

    if len(name) > 50:
        await message.answer("Максимум 50 символов.")
        return

    user_id = get_user_id(message.from_user)
    tracker_id = create_tracker(user_id, name)
    await state.clear()

    text, markup = tracker_screen(user_id, tracker_id)

    await message.answer(
        f"✅ Трекер «{name}» создан.",
        reply_markup=main_keyboard,
    )
    await message.answer(text, reply_markup=markup)


# =========================================================
# СПИСОК И ОТКРЫТИЕ ТРЕКЕРОВ
# =========================================================

@dp.callback_query(F.data == "back_to_trackers")
async def back_to_trackers(callback: CallbackQuery) -> None:
    user_id = get_user_id(callback.from_user)
    trackers = get_trackers(user_id)

    if trackers:
        await callback.message.edit_text(
            "Выбери трекер:",
            reply_markup=trackers_keyboard(trackers),
        )
    else:
        await callback.message.edit_text("У тебя пока нет трекеров.")

    await callback.answer()


@dp.callback_query(F.data.startswith("open_tracker:"))
async def open_tracker(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)

    text, markup = tracker_screen(user_id, tracker_id)

    if not text:
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


# =========================================================
# БЫСТРАЯ ОТМЕТКА НА СЕГОДНЯ
# =========================================================

@dp.callback_query(F.data.startswith("quick_mark:"))
async def quick_mark(callback: CallbackQuery) -> None:
    option_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    option = get_option(user_id, option_id)

    if not option:
        await callback.answer("Кнопка не найдена.", show_alert=True)
        return

    set_event(user_id, option_id, berlin_today())
    await callback.answer(f"Отмечено: {option['name']}", show_alert=True)


# =========================================================
# НАСТРОЙКИ ТРЕКЕРА
# =========================================================

@dp.callback_query(F.data.startswith("tracker_settings:"))
async def tracker_settings(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    tracker = get_tracker(user_id, tracker_id)

    if not tracker:
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    await callback.message.edit_text(
        f"⚙️ Настройки трекера\n\n{tracker['name']}",
        reply_markup=tracker_settings_keyboard(
            tracker_id,
            int(tracker["is_pinned"]),
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("toggle_pin:"))
async def toggle_pin_callback(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)

    if not toggle_pin(user_id, tracker_id):
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    tracker = get_tracker(user_id, tracker_id)

    await callback.message.edit_reply_markup(
        reply_markup=tracker_settings_keyboard(
            tracker_id,
            int(tracker["is_pinned"]),
        )
    )

    await callback.answer(
        "Трекер закреплён." if int(tracker["is_pinned"]) else "Трекер откреплён."
    )


# =========================================================
# ДОБАВЛЕНИЕ КНОПКИ
# =========================================================

@dp.callback_query(F.data.startswith("add_option:"))
async def add_option_start(callback: CallbackQuery, state: FSMContext) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)

    if not get_tracker(user_id, tracker_id):
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    await state.update_data(tracker_id=tracker_id)
    await state.set_state(CreateOptionState.waiting_for_name)

    await callback.message.answer("Напиши название новой кнопки.")
    await callback.answer()


@dp.message(CreateOptionState.waiting_for_name)
async def add_option_finish(message: Message, state: FSMContext) -> None:
    name = message.text.strip() if message.text else ""

    if not name:
        await message.answer("Название не должно быть пустым.")
        return

    if len(name) > 40:
        await message.answer("Максимум 40 символов.")
        return

    data = await state.get_data()
    tracker_id = data["tracker_id"]
    user_id = get_user_id(message.from_user)

    if not add_option(user_id, tracker_id, name):
        await message.answer("Трекер не найден.")
        await state.clear()
        return

    await state.clear()

    text, markup = tracker_screen(user_id, tracker_id)

    await message.answer(
        f"✅ Кнопка «{name}» добавлена.",
        reply_markup=main_keyboard,
    )
    await message.answer(text, reply_markup=markup)


# =========================================================
# ПОСТАВИТЬ ОТМЕТКУ НА ДАТУ
# =========================================================

@dp.callback_query(F.data.startswith("choose_option_for_date:"))
async def choose_option_for_date(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    options = get_options(user_id, tracker_id)

    if not options:
        await callback.answer(
            "Сначала добавь хотя бы одну кнопку.",
            show_alert=True,
        )
        return

    await callback.message.edit_text(
        "Сначала выбери нужную кнопку:",
        reply_markup=option_picker_keyboard(options, tracker_id),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("pick_option_for_date:"))
async def pick_option_for_date(callback: CallbackQuery) -> None:
    option_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    option = get_option(user_id, option_id)

    if not option:
        await callback.answer("Кнопка не найдена.", show_alert=True)
        return

    await callback.message.edit_text(
        f"Выбрано: {option['name']}\n\nТеперь выбери дату:",
        reply_markup=date_picker_keyboard(
            option_id,
            int(option["tracker_id"]),
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("save_date:"))
async def save_quick_date(callback: CallbackQuery) -> None:
    _, option_id_text, choice = callback.data.split(":")
    option_id = int(option_id_text)
    user_id = get_user_id(callback.from_user)
    option = get_option(user_id, option_id)

    if not option:
        await callback.answer("Кнопка не найдена.", show_alert=True)
        return

    current = berlin_today()

    if choice == "today":
        selected_date = current
    elif choice == "yesterday":
        selected_date = current - timedelta(days=1)
    elif choice == "tomorrow":
        selected_date = current + timedelta(days=1)
    else:
        await callback.answer("Неизвестная дата.", show_alert=True)
        return

    set_event(user_id, option_id, selected_date)

    await callback.message.edit_text(
        f"✅ Отмечено:\n\n"
        f"{option['name']}\n"
        f"{selected_date.strftime('%d.%m.%Y')}",
        reply_markup=tracker_settings_keyboard(
            int(option["tracker_id"]),
            int(get_tracker(user_id, int(option["tracker_id"]))["is_pinned"]),
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("manual_date:"))
async def manual_date_start(callback: CallbackQuery, state: FSMContext) -> None:
    _, option_id_text, tracker_id_text = callback.data.split(":")
    option_id = int(option_id_text)
    tracker_id = int(tracker_id_text)

    await state.update_data(
        option_id=option_id,
        tracker_id=tracker_id,
    )
    await state.set_state(ManualDateState.waiting_for_date)

    await callback.message.answer(
        "Напиши дату в формате:\n\n25.07.2026"
    )
    await callback.answer()


@dp.message(ManualDateState.waiting_for_date)
async def manual_date_finish(message: Message, state: FSMContext) -> None:
    entered = message.text.strip() if message.text else ""

    try:
        selected_date = datetime.strptime(entered, "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Неправильный формат. Пример: 25.07.2026")
        return

    data = await state.get_data()
    option_id = data["option_id"]
    tracker_id = data["tracker_id"]
    user_id = get_user_id(message.from_user)
    option = get_option(user_id, option_id)

    if not option:
        await message.answer("Кнопка не найдена.")
        await state.clear()
        return

    set_event(user_id, option_id, selected_date)
    await state.clear()

    tracker = get_tracker(user_id, tracker_id)

    await message.answer(
        f"✅ Отмечено:\n\n"
        f"{option['name']}\n"
        f"{selected_date.strftime('%d.%m.%Y')}",
        reply_markup=main_keyboard,
    )

    await message.answer(
        f"⚙️ Настройки трекера\n\n{tracker['name']}",
        reply_markup=tracker_settings_keyboard(
            tracker_id,
            int(tracker["is_pinned"]),
        ),
    )


# =========================================================
# КАЛЕНДАРЬ
# =========================================================

@dp.callback_query(F.data.startswith("calendar:"))
async def open_calendar(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    tracker = get_tracker(user_id, tracker_id)

    if not tracker:
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    current = berlin_today()

    await callback.message.edit_text(
        calendar_text(user_id, tracker_id, current.year, current.month),
        reply_markup=calendar_keyboard(
            tracker_id,
            current.year,
            current.month,
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("calendar_month:"))
async def change_calendar_month(callback: CallbackQuery) -> None:
    _, tracker_id_text, year_text, month_text = callback.data.split(":")
    tracker_id = int(tracker_id_text)
    year = int(year_text)
    month = int(month_text)
    user_id = get_user_id(callback.from_user)

    await callback.message.edit_text(
        calendar_text(user_id, tracker_id, year, month),
        reply_markup=calendar_keyboard(tracker_id, year, month),
    )
    await callback.answer()


# =========================================================
# ИЗМЕНЕНИЕ И УДАЛЕНИЕ ОТМЕТОК
# =========================================================

@dp.callback_query(F.data.startswith("edit_events:"))
async def edit_events(callback: CallbackQuery) -> None:
    _, tracker_id_text, year_text, month_text = callback.data.split(":")
    tracker_id = int(tracker_id_text)
    year = int(year_text)
    month = int(month_text)
    user_id = get_user_id(callback.from_user)
    events = get_month_events(user_id, tracker_id, year, month)

    if not events:
        await callback.answer("В этом месяце нет отметок.", show_alert=True)
        return

    await callback.message.edit_text(
        "Выбери отметку, которую хочешь изменить:",
        reply_markup=event_list_keyboard(
            events,
            tracker_id,
            year,
            month,
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("edit_event:"))
async def edit_event(callback: CallbackQuery) -> None:
    _, event_id_text, tracker_id_text = callback.data.split(":")
    event_id = int(event_id_text)
    tracker_id = int(tracker_id_text)

    await callback.message.edit_text(
        "Что сделать с этой отметкой?",
        reply_markup=edit_event_keyboard(event_id, tracker_id),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("change_event:"))
async def change_event(callback: CallbackQuery) -> None:
    _, event_id_text, tracker_id_text = callback.data.split(":")
    event_id = int(event_id_text)
    tracker_id = int(tracker_id_text)
    user_id = get_user_id(callback.from_user)
    options = get_options(user_id, tracker_id)

    if not options:
        await callback.answer("В трекере нет кнопок.", show_alert=True)
        return

    await callback.message.edit_text(
        "Выбери новую отметку:",
        reply_markup=change_event_options_keyboard(
            options,
            event_id,
            tracker_id,
        ),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("replace_event:"))
async def replace_event(callback: CallbackQuery) -> None:
    _, event_id_text, option_id_text, tracker_id_text = callback.data.split(":")
    event_id = int(event_id_text)
    option_id = int(option_id_text)
    tracker_id = int(tracker_id_text)
    user_id = get_user_id(callback.from_user)

    option = get_option(user_id, option_id)

    if not option:
        await callback.answer("Кнопка не найдена.", show_alert=True)
        return

    with db() as connection:
        event = connection.execute(
            """
            SELECT events.id
            FROM events
            JOIN trackers ON trackers.id = events.tracker_id
            WHERE events.id = ? AND trackers.user_id = ?
            """,
            (event_id, user_id),
        ).fetchone()

        if not event:
            await callback.answer("Отметка не найдена.", show_alert=True)
            return

        connection.execute(
            "UPDATE events SET option_id = ? WHERE id = ?",
            (option_id, event_id),
        )

    await callback.message.edit_text(
        f"✅ Отметка изменена на «{option['name']}».",
        reply_markup=InlineKeyboardBuilder()
        .button(
            text="◀️ Вернуться в календарь",
            callback_data=f"calendar:{tracker_id}",
        )
        .as_markup(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("delete_event:"))
async def delete_event_callback(callback: CallbackQuery) -> None:
    _, event_id_text, tracker_id_text = callback.data.split(":")
    event_id = int(event_id_text)
    tracker_id = int(tracker_id_text)
    user_id = get_user_id(callback.from_user)

    if not delete_event(user_id, event_id):
        await callback.answer("Отметка не найдена.", show_alert=True)
        return

    await callback.message.edit_text(
        "✅ Отметка удалена.",
        reply_markup=InlineKeyboardBuilder()
        .button(
            text="◀️ Вернуться в календарь",
            callback_data=f"calendar:{tracker_id}",
        )
        .as_markup(),
    )
    await callback.answer()


# =========================================================
# УДАЛЕНИЕ ТРЕКЕРА
# =========================================================

@dp.callback_query(F.data.startswith("delete_tracker_confirm:"))
async def delete_tracker_confirm(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)
    tracker = get_tracker(user_id, tracker_id)

    if not tracker:
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    await callback.message.edit_text(
        f"Удалить трекер «{tracker['name']}»?\n\n"
        "Все кнопки и отметки тоже будут удалены.",
        reply_markup=delete_tracker_keyboard(tracker_id),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("delete_tracker_yes:"))
async def delete_tracker_yes(callback: CallbackQuery) -> None:
    tracker_id = int(callback.data.split(":")[1])
    user_id = get_user_id(callback.from_user)

    if not delete_tracker(user_id, tracker_id):
        await callback.answer("Трекер не найден.", show_alert=True)
        return

    trackers = get_trackers(user_id)

    if trackers:
        await callback.message.edit_text(
            "✅ Трекер удалён.\n\nВыбери другой:",
            reply_markup=trackers_keyboard(trackers),
        )
    else:
        await callback.message.edit_text(
            "✅ Трекер удалён.\n\nУ тебя больше нет трекеров."
        )

    await callback.answer("Трекер удалён.")


# =========================================================
# ЗАПУСК
# =========================================================

async def main() -> None:
    init_database()
    print("Smart Tracker v1.1 запущен — доступ только владельцу")

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())