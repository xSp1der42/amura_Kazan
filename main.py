import asyncio
import html
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from dotenv import load_dotenv
from flask import Flask

# Загружаем переменные окружения
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
CHANNEL_ID = os.getenv("CHANNEL_ID")
BOT_LINK = os.getenv("BOT_LINK")

# Казань живёт по московскому времени круглый год (UTC+3)
TZ = timezone(timedelta(hours=3), "MSK")

# Файл, в котором хранится расписание. Можно переопределить через SCHEDULE_FILE.
SCHEDULE_FILE = Path(
    os.getenv("SCHEDULE_FILE", str(Path(__file__).with_name("schedule.json")))
)

POST_HEADER = "<b>Новая предложка:</b>\n\n"
SCHEDULER_INTERVAL = 15
SCHEDULE_PAGE_SIZE = 10
MAX_PUBLISH_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=1)
# Если бот был недоступен дольше этого времени, пост не публикуется автоматически:
# админ получает уведомление и сам решает, выходить ему сейчас или перенести.
MISSED_GRACE = timedelta(hours=2)

# Подпись к опубликованным постам
SIGNATURE = (
    "\n\n"
    "<b><a href='https://t.me/kaza1n'>✅ Ищу тебя Казань</a></b>\n"
    f"<b><a href='{BOT_LINK}'>✅ Предложить новость</a></b>"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("amura")

# Инициализация бота
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)

dp = Dispatcher()


class ScheduleStates(StatesGroup):
    waiting_time = State()


# === ХРАНИЛИЩЕ РАСПИСАНИЯ ===

jobs_lock = asyncio.Lock()
jobs: list[dict] = []


def parse_job_datetime(value: str) -> datetime:
    """Разбирает время из файла расписания и приводит его к часовому поясу Казани."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def job_time(job: dict) -> datetime:
    return parse_job_datetime(job["publish_at"])


def load_jobs() -> list[dict]:
    if not SCHEDULE_FILE.exists():
        return []

    try:
        raw = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("Не удалось прочитать расписание %s", SCHEDULE_FILE)
        try:
            SCHEDULE_FILE.replace(
                SCHEDULE_FILE.with_name(SCHEDULE_FILE.name + ".corrupt")
            )
        except OSError:
            pass
        return []

    if not isinstance(raw, list):
        logger.error("Файл расписания повреждён: ожидался список")
        return []

    result = []
    for item in raw:
        try:
            if not isinstance(item, dict):
                continue
            if not item.get("id") or not item.get("publish_at"):
                continue
            if item.get("kind") not in ("photo", "text"):
                continue
            if item["kind"] == "photo" and not item.get("photo_file_id"):
                continue
            parse_job_datetime(item["publish_at"])
            if item.get("status") not in ("scheduled", "missed", "failed"):
                item["status"] = "scheduled"
            result.append(item)
        except Exception:
            logger.warning("Пропускаю повреждённую запись расписания: %r", item)

    return result


def save_jobs() -> None:
    SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SCHEDULE_FILE.with_name(SCHEDULE_FILE.name + ".tmp")
    tmp.write_text(
        json.dumps(jobs, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, SCHEDULE_FILE)


async def get_jobs() -> list[dict]:
    async with jobs_lock:
        return sorted(
            (dict(job) for job in jobs),
            key=lambda job: (
                job.get("status") in ("missed", "failed"),
                job_time(job),
            ),
        )


async def find_job(job_id: str) -> dict | None:
    async with jobs_lock:
        for job in jobs:
            if job["id"] == job_id:
                return dict(job)
    return None


async def add_job(job: dict) -> None:
    async with jobs_lock:
        existing_ids = {item["id"] for item in jobs}
        while job["id"] in existing_ids:
            job["id"] = uuid.uuid4().hex[:8]
        jobs.append(job)
        save_jobs()


async def update_job(job_id: str, **fields) -> dict | None:
    async with jobs_lock:
        for job in jobs:
            if job["id"] == job_id:
                job.update(fields)
                save_jobs()
                return dict(job)
    return None


async def remove_job(job_id: str) -> dict | None:
    async with jobs_lock:
        for index, job in enumerate(jobs):
            if job["id"] == job_id:
                jobs.pop(index)
                save_jobs()
                return dict(job)
    return None


def job_is_overdue(job: dict, now: datetime) -> bool:
    return (
        job.get("status", "scheduled") == "scheduled"
        and job_time(job) < now - MISSED_GRACE
    )


def job_is_due(job: dict, now: datetime) -> bool:
    if job.get("status", "scheduled") != "scheduled":
        return False

    if job_time(job) > now or job_is_overdue(job, now):
        return False

    retry_at = job.get("retry_at")
    if retry_at:
        try:
            if parse_job_datetime(retry_at) > now:
                return False
        except (TypeError, ValueError):
            pass

    return True


# === КЛАВИАТУРЫ ===

def get_admin_keyboard(user_id: int, message_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Принять",
                callback_data=f"appr:{user_id}:{message_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"rejl:{user_id}:{message_id}"
            )
        ]
    ])


def get_accept_keyboard(user_id: int, message_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚀 Опубликовать сейчас",
                callback_data=f"now:{user_id}:{message_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="🕓 Назначить время",
                callback_data=f"sched:{user_id}:{message_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"back:{user_id}:{message_id}"
            )
        ]
    ])


def get_scheduled_keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🚀 Опубликовать сейчас",
                callback_data=f"jobnow:{job_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="✏️ Изменить время",
                callback_data=f"resch:{job_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="❌ Отменить",
                callback_data=f"unsch:{job_id}"
            )
        ]
    ])


def get_prompt_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="⬅️ Отмена",
                callback_data="schcancel"
            )
        ]
    ])


# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ===

async def ensure_admin(callback: CallbackQuery) -> bool:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа.", show_alert=True)
        return False
    return True


def parse_user_message_ids(data: str) -> tuple[int, int]:
    parts = data.split(":")
    if len(parts) != 3:
        raise ValueError("Некорректные данные кнопки")
    return int(parts[1]), int(parts[2])


def strip_post_header(text: str) -> str:
    for prefix in (POST_HEADER, POST_HEADER.rstrip()):
        if text.startswith(prefix):
            return text[len(prefix):].lstrip("\n")
    return text


def post_from_message(message: Message) -> dict | None:
    if message.photo:
        return {
            "kind": "photo",
            "photo_file_id": message.photo[-1].file_id,
            "content": strip_post_header(message.html_text or ""),
        }

    if message.text:
        return {
            "kind": "text",
            "content": strip_post_header(message.html_text or ""),
        }

    return None


def post_view_text(post: dict) -> str:
    return POST_HEADER + post["content"]


def make_job(
    post: dict,
    publish_at: datetime,
    admin_chat_id: int,
    admin_message_id: int,
    user_id: int,
    user_msg_id: int,
) -> dict:
    return {
        "id": uuid.uuid4().hex[:8],
        "publish_at": publish_at.isoformat(),
        "kind": post["kind"],
        "content": post["content"],
        "photo_file_id": post.get("photo_file_id"),
        "user_id": user_id,
        "user_msg_id": user_msg_id,
        "admin_chat_id": admin_chat_id,
        "admin_message_id": admin_message_id,
        "status": "scheduled",
        "attempts": 0,
        "created_at": datetime.now(TZ).isoformat(),
    }


def job_snippet(job: dict, limit: int = 60) -> str:
    text = job.get("content") or ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        return "фото" if job.get("kind") == "photo" else "без текста"

    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"

    return text


def format_job_time(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M")


def format_short_time(dt: datetime) -> str:
    return dt.strftime("%d.%m %H:%M")


def scheduled_status_text(job: dict) -> str:
    return (
        f"🕓 <b>Запланировано на {format_job_time(job_time(job))}</b>\n\n"
        f"<i>{html.escape(job_snippet(job, 200))}</i>"
    )


def missed_status_text(job: dict) -> str:
    return (
        "⚠️ <b>Пропущено время публикации</b>\n\n"
        f"Было запланировано на <b>{format_job_time(job_time(job))}</b>.\n\n"
        f"<i>{html.escape(job_snippet(job, 200))}</i>"
    )


def failed_status_text(job: dict) -> str:
    error = job.get("last_error") or "неизвестная ошибка"
    return (
        "⚠️ <b>Не удалось опубликовать</b>\n\n"
        f"<i>{html.escape(job_snippet(job, 200))}</i>\n\n"
        f"<code>{html.escape(error)}</code>"
    )


def job_status_text(job: dict) -> str:
    status = job.get("status")
    if status == "missed":
        return missed_status_text(job)
    if status == "failed":
        return failed_status_text(job)
    return scheduled_status_text(job)


def build_schedule_view(
    sorted_jobs: list[dict],
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not sorted_jobs:
        return (
            (
                "🗓 <b>Запланированные публикации</b>\n\n"
                "Пока ничего не запланировано."
            ),
            None,
        )

    total = len(sorted_jobs)
    pages = max(1, (total + SCHEDULE_PAGE_SIZE - 1) // SCHEDULE_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * SCHEDULE_PAGE_SIZE
    shown_jobs = sorted_jobs[start:start + SCHEDULE_PAGE_SIZE]

    lines = ["🗓 <b>Запланированные публикации</b>", ""]
    buttons = []

    for index, job in enumerate(shown_jobs, start + 1):
        dt = job_time(job)
        snippet = job_snippet(job, 50)
        status = job.get("status")
        is_problem = status in ("missed", "failed")
        marker = "⚠️ " if is_problem else ""
        button_marker = "⚠️" if is_problem else "❌"
        suffix = ""
        if status == "missed":
            suffix = " <i>(пропущено)</i>"
        elif status == "failed":
            suffix = " <i>(ошибка)</i>"

        lines.append(
            f"{index}. {marker}<b>{format_job_time(dt)}</b> — "
            f"{html.escape(snippet)}{suffix}"
        )
        buttons.append([
            InlineKeyboardButton(
                text=f"{button_marker} {format_short_time(dt)} — {snippet[:20]}",
                callback_data=f"unsch:{job['id']}:{page}"
            )
        ])

    nav_buttons = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"schedpage:{page - 1}"
            )
        )
    if page < pages - 1:
        nav_buttons.append(
            InlineKeyboardButton(
                text="➡️ Далее",
                callback_data=f"schedpage:{page + 1}"
            )
        )
    if nav_buttons:
        buttons.append(nav_buttons)

    lines.append("")
    if pages > 1:
        lines.append(f"Страница {page + 1} из {pages}.")
    lines.append("Нажмите на публикацию, чтобы отменить её.")

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def edit_post_message(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        if message.photo:
            await message.edit_caption(
                caption=text,
                reply_markup=reply_markup,
            )
        else:
            await message.edit_text(
                text=text,
                reply_markup=reply_markup,
            )
    except Exception as exc:
        if "message is not modified" not in str(exc):
            logger.warning("Не удалось изменить сообщение: %s", exc)


async def edit_job_message(
    job: dict,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        if job["kind"] == "photo":
            await bot.edit_message_caption(
                chat_id=job["admin_chat_id"],
                message_id=job["admin_message_id"],
                caption=text,
                reply_markup=reply_markup,
            )
        else:
            await bot.edit_message_text(
                chat_id=job["admin_chat_id"],
                message_id=job["admin_message_id"],
                text=text,
                reply_markup=reply_markup,
            )
    except Exception as exc:
        if "message is not modified" not in str(exc):
            logger.warning("Не удалось изменить сообщение с постом: %s", exc)


async def edit_reply_markup_safe(
    message: Message,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    try:
        await message.edit_reply_markup(reply_markup=reply_markup)
    except Exception as exc:
        logger.warning("Не удалось изменить кнопки сообщения: %s", exc)


async def publish_post(job: dict) -> None:
    content = (job.get("content") or "") + SIGNATURE

    if job["kind"] == "photo":
        await bot.send_photo(
            chat_id=CHANNEL_ID,
            photo=job["photo_file_id"],
            caption=content,
        )
    else:
        await bot.send_message(
            chat_id=CHANNEL_ID,
            text=content,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    # Уведомление автора
    try:
        await bot.send_message(
            chat_id=job["user_id"],
            text="🎉 <b>Ваша новость опубликована в канале!</b>",
            reply_to_message_id=job["user_msg_id"],
        )
    except Exception:
        logger.debug(
            "Не удалось уведомить автора %s",
            job.get("user_id"),
            exc_info=True,
        )


TIME_RE = re.compile(
    r"^(?:(?P<daypart>сегодня|завтра)\s+)?"
    r"(?:(?P<day>\d{1,2})[./](?P<month>\d{1,2})"
    r"(?:[./](?P<year>\d{2,4}))?\s+)?"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})$"
)


def parse_publish_time(raw: str) -> datetime:
    """Понимает форматы: 25.12.2026 18:30, 25.12 18:30, 18:30, завтра 10:00."""
    text = raw.strip().lower().replace("ё", "е").replace(",", " ")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+в\s+", " ", text)
    text = re.sub(r"^в\s+", "", text)

    match = TIME_RE.fullmatch(text)
    if not match:
        raise ValueError("Не понял дату. Пример: 25.12.2026 18:30")

    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    if hour > 23 or minute > 59:
        raise ValueError("Проверьте время: часы 00–23, минуты 00–59.")

    now = datetime.now(TZ)
    daypart = match.group("daypart")
    day_raw = match.group("day")

    if daypart:
        if day_raw:
            raise ValueError(
                "Укажите либо «сегодня/завтра», либо дату, но не оба сразу."
            )
        base = now + timedelta(days=1 if daypart == "завтра" else 0)
        result = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if result <= now:
            raise ValueError("Это время уже прошло. Укажите будущее время.")
        return result

    if not day_raw:
        result = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if result <= now:
            result += timedelta(days=1)
        return result

    day = int(day_raw)
    month = int(match.group("month"))
    year_raw = match.group("year")

    if year_raw:
        year = int(year_raw)
        if year < 100:
            year += 2000
        try:
            result = datetime(year, month, day, hour, minute, tzinfo=TZ)
        except ValueError:
            raise ValueError("Такой даты нет. Проверьте день и месяц.")
        if result <= now:
            raise ValueError("Это время уже прошло. Укажите будущее время.")
        return result

    candidates = []
    for year in (now.year, now.year + 1):
        try:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=TZ))
        except ValueError:
            pass

    if not candidates:
        raise ValueError("Такой даты нет. Проверьте день и месяц.")

    for result in candidates:
        if result > now:
            return result

    raise ValueError("Это время уже прошло. Укажите будущее время.")


# === 0. КОМАНДА /START ===
@dp.message(CommandStart())
async def cmd_start(message: Message):
    if message.from_user.id == ADMIN_ID:
        await message.answer(
            "👋 <b>Админ-панель</b>\n\n"
            "Здесь можно принимать предложки и назначать время публикации.\n\n"
            "🗓 /schedule — все запланированные публикации."
        )
        return

    welcome_text = (
        "👋 Привет!\n\n"
        "Это бот предложки для: <b>Ищу тебя Казань</b>\n"
        "Отправь свое сообщение (фото с текстом или просто текст), "
        "и мы опубликуем его в нашем канале."
    )

    await message.answer(welcome_text)


# === 0.1. РАСПИСАНИЕ ПУБЛИКАЦИЙ ===
@dp.message(Command("schedule"), F.from_user.id == ADMIN_ID)
async def cmd_schedule(message: Message):
    sorted_jobs = await get_jobs()
    text, reply_markup = build_schedule_view(sorted_jobs, page=0)
    await message.answer(text, reply_markup=reply_markup)


@dp.callback_query(F.data.startswith("schedpage:"))
async def show_schedule_page(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    try:
        page = int(callback.data.split(":", 1)[1])
    except ValueError:
        page = 0

    sorted_jobs = await get_jobs()
    text, reply_markup = build_schedule_view(sorted_jobs, page=page)
    await edit_post_message(callback.message, text, reply_markup)
    await callback.answer()


# === 1. ОБРАБОТКА ФОТО ===
@dp.message(StateFilter(None), F.photo)
async def handle_photo_post(message: Message):
    await message.reply("✅ Ваша новость отправлена на модерацию!")

    caption = message.html_text if message.html_text else ""

    await bot.send_photo(
        chat_id=ADMIN_ID,
        photo=message.photo[-1].file_id,
        caption=f"{POST_HEADER}{caption}",
        reply_markup=get_admin_keyboard(
            message.from_user.id,
            message.message_id
        )
    )


# === 1.1. ОБРАБОТКА ТЕКСТА ===
@dp.message(StateFilter(None), F.text)
async def handle_text_post(message: Message):
    if message.text.startswith("/"):
        return

    await message.reply("✅ Ваша новость отправлена на модерацию!")

    await bot.send_message(
        chat_id=ADMIN_ID,
        text=f"{POST_HEADER}{message.html_text}",
        reply_markup=get_admin_keyboard(
            message.from_user.id,
            message.message_id
        )
    )


# === 2. ПРИНЯТИЕ ПОСТА (ВЫБОР: СЕЙЧАС ИЛИ ПО ВРЕМЕНИ) ===
@dp.callback_query(F.data.startswith("appr:"))
async def accept_post(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    try:
        user_id, user_msg_id = parse_user_message_ids(callback.data)
    except ValueError:
        await callback.answer("Некорректные данные кнопки.", show_alert=True)
        return

    await edit_reply_markup_safe(
        callback.message,
        get_accept_keyboard(user_id, user_msg_id),
    )
    await callback.answer()


# === 2.1. НАЗАД К ОСНОВНЫМ КНОПКАМ ===
@dp.callback_query(F.data.startswith("back:"))
async def back_to_admin_keyboard(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    try:
        user_id, user_msg_id = parse_user_message_ids(callback.data)
    except ValueError:
        await callback.answer("Некорректные данные кнопки.", show_alert=True)
        return

    await edit_reply_markup_safe(
        callback.message,
        get_admin_keyboard(user_id, user_msg_id),
    )
    await callback.answer()


# === 2.2. ОПУБЛИКОВАТЬ СРАЗУ ===
@dp.callback_query(F.data.startswith("now:"))
async def publish_now(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    try:
        user_id, user_msg_id = parse_user_message_ids(callback.data)
    except ValueError:
        await callback.answer("Некорректные данные кнопки.", show_alert=True)
        return

    post = post_from_message(callback.message)
    if not post:
        await callback.answer("Не удалось прочитать пост.", show_alert=True)
        return

    job = make_job(
        post=post,
        publish_at=datetime.now(TZ),
        admin_chat_id=callback.message.chat.id,
        admin_message_id=callback.message.message_id,
        user_id=user_id,
        user_msg_id=user_msg_id,
    )

    await edit_post_message(callback.message, "⏳ <b>Публикую...</b>")
    await callback.answer()

    try:
        await publish_post(job)
    except Exception as exc:
        logger.exception("Не удалось опубликовать пост сразу")
        await edit_post_message(
            callback.message,
            post_view_text(post),
            get_accept_keyboard(user_id, user_msg_id),
        )
        await callback.message.answer(
            f"⚠️ Не удалось опубликовать: {html.escape(str(exc)[:300])}"
        )
        return

    await edit_post_message(callback.message, "✅ <b>Опубликовано в канал!</b>")


# === 2.3. НАЗНАЧИТЬ ВРЕМЯ НОВОМУ ПОСТУ ===
@dp.callback_query(F.data.startswith("sched:"))
async def ask_publish_time(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin(callback):
        return

    try:
        user_id, user_msg_id = parse_user_message_ids(callback.data)
    except ValueError:
        await callback.answer("Некорректные данные кнопки.", show_alert=True)
        return

    post = post_from_message(callback.message)
    if not post:
        await callback.answer("Не удалось прочитать пост.", show_alert=True)
        return

    await state.set_state(ScheduleStates.waiting_time)
    await state.set_data({
        "mode": "new",
        "post": {
            **post,
            "user_id": user_id,
            "user_msg_id": user_msg_id,
        },
        "admin_chat_id": callback.message.chat.id,
        "admin_message_id": callback.message.message_id,
    })

    await edit_post_message(
        callback.message,
        "🕓 <b>Когда опубликовать?</b>\n\n"
        "Отправьте дату и время одним сообщением, например:\n"
        "<code>25.12.2026 18:30</code>\n\n"
        "Можно короче:\n"
        "<code>25.12 18:30</code> — ближайшая такая дата\n"
        "<code>18:30</code> — сегодня или завтра\n"
        "<code>завтра 10:00</code>\n\n"
        "Время — Казань (МСК, UTC+3).",
        get_prompt_keyboard(),
    )
    await callback.answer()


# === 2.4. ВВОД ВРЕМЕНИ ===
@dp.message(ScheduleStates.waiting_time, F.text)
async def handle_publish_time(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await state.clear()
        return

    if message.text.startswith("/"):
        await message.answer(
            "Чтобы отменить назначение времени, нажмите «⬅️ Отмена» "
            "под сообщением с запросом времени."
        )
        return

    try:
        publish_at = parse_publish_time(message.text)
    except ValueError as exc:
        await message.answer(
            f"⚠️ {html.escape(str(exc))}\n\n"
            "Попробуйте ещё раз, например: <code>25.12.2026 18:30</code>"
        )
        return

    data = await state.get_data()
    mode = data.get("mode")

    if mode == "reschedule":
        job = await find_job(data.get("job_id", ""))
        if not job:
            await state.clear()
            await message.answer(
                "⚠️ Публикация не найдена — возможно, она уже вышла или отменена."
            )
            return

        updated = await update_job(
            job["id"],
            publish_at=publish_at.isoformat(),
            status="scheduled",
            attempts=0,
            retry_at=None,
            last_error=None,
        )
        await state.clear()

        if not updated:
            await message.answer(
                "⚠️ Публикация не найдена — возможно, она уже вышла или отменена."
            )
            return

        await edit_job_message(
            updated,
            scheduled_status_text(updated),
            get_scheduled_keyboard(updated["id"]),
        )

        await message.answer(
            f"✅ Время изменено: <b>{format_job_time(publish_at)}</b>"
        )
        return

    post = data.get("post")
    if not post:
        await state.clear()
        await message.answer("⚠️ Не удалось восстановить пост. Примите его заново.")
        return

    job = make_job(
        post=post,
        publish_at=publish_at,
        admin_chat_id=data["admin_chat_id"],
        admin_message_id=data["admin_message_id"],
        user_id=post["user_id"],
        user_msg_id=post["user_msg_id"],
    )

    await add_job(job)
    await state.clear()

    await edit_job_message(
        job,
        scheduled_status_text(job),
        get_scheduled_keyboard(job["id"]),
    )

    await message.answer(
        f"🕓 Запланировано на <b>{format_job_time(publish_at)}</b>\n\n"
        "Всё расписание: /schedule"
    )


# === 2.5. ОТМЕНА ВВОДА ВРЕМЕНИ ===
@dp.callback_query(F.data == "schcancel")
async def cancel_publish_time_input(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin(callback):
        return

    data = await state.get_data()
    await state.clear()

    if data.get("mode") == "reschedule":
        job = await find_job(data.get("job_id", ""))
        if job:
            await edit_job_message(
                job,
                job_status_text(job),
                get_scheduled_keyboard(job["id"]),
            )
        else:
            await edit_post_message(callback.message, "⚠️ Публикация не найдена.")
    else:
        post = data.get("post")
        if post:
            await edit_post_message(
                callback.message,
                post_view_text(post),
                get_accept_keyboard(post["user_id"], post["user_msg_id"]),
            )
        else:
            await edit_post_message(callback.message, "Отменено.")

    await callback.answer("Отменено")


# === 2.6. ИЗМЕНИТЬ ВРЕМЯ УЖЕ ЗАПЛАНИРОВАННОГО ПОСТА ===
@dp.callback_query(F.data.startswith("resch:"))
async def reschedule_post(callback: CallbackQuery, state: FSMContext):
    if not await ensure_admin(callback):
        return

    job_id = callback.data.split(":", 1)[1]
    job = await find_job(job_id)
    if not job:
        await callback.answer(
            "Публикация не найдена — возможно, она уже вышла или отменена.",
            show_alert=True,
        )
        return

    await state.set_state(ScheduleStates.waiting_time)
    await state.set_data({
        "mode": "reschedule",
        "job_id": job["id"],
    })

    await edit_job_message(
        job,
        "🕓 <b>Новое время публикации</b>\n\n"
        f"Сейчас: <b>{format_job_time(job_time(job))}</b>\n\n"
        "Отправьте новую дату и время одним сообщением, например:\n"
        "<code>25.12.2026 18:30</code>\n\n"
        "Время — Казань (МСК, UTC+3).",
        get_prompt_keyboard(),
    )
    await callback.answer()


# === 2.7. ОТМЕНИТЬ ЗАПЛАНИРОВАННЫЙ ПОСТ ===
@dp.callback_query(F.data.startswith("unsch:"))
async def cancel_scheduled_post(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    parts = callback.data.split(":")
    job_id = parts[1]
    page = 0
    if len(parts) > 2:
        try:
            page = int(parts[2])
        except ValueError:
            page = 0

    job = await remove_job(job_id)
    if not job:
        await callback.answer(
            "Публикация не найдена — возможно, она уже вышла или отменена.",
            show_alert=True,
        )
        return

    await edit_job_message(job, "❌ <b>Публикация отменена</b>")

    # Если кнопка нажата в списке /schedule, обновляем и сам список.
    if (
        callback.message
        and callback.message.message_id != job["admin_message_id"]
    ):
        sorted_jobs = await get_jobs()
        text, reply_markup = build_schedule_view(sorted_jobs, page=page)
        await edit_post_message(callback.message, text, reply_markup)

    await callback.answer("Отменено")


# === 2.8. ОПУБЛИКОВАТЬ ЗАПЛАНИРОВАННЫЙ ПОСТ СРАЗУ ===
@dp.callback_query(F.data.startswith("jobnow:"))
async def publish_scheduled_now(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    job_id = callback.data.split(":", 1)[1]
    job = await find_job(job_id)
    if not job:
        await callback.answer(
            "Публикация не найдена — возможно, она уже вышла или отменена.",
            show_alert=True,
        )
        return

    await edit_job_message(job, "⏳ <b>Публикую...</b>")
    await callback.answer()

    try:
        await publish_post(job)
    except Exception as exc:
        logger.exception("Не удалось опубликовать запланированный пост %s", job_id)
        await edit_job_message(
            job,
            job_status_text(job),
            get_scheduled_keyboard(job["id"]),
        )
        await callback.message.answer(
            f"⚠️ Не удалось опубликовать: {html.escape(str(exc)[:300])}"
        )
        return

    await remove_job(job_id)
    await edit_job_message(job, "✅ <b>Опубликовано в канал!</b>")


# === 3. ОТКЛОНЕНИЕ ПОСТА ===
@dp.callback_query(F.data.startswith("rejl:"))
async def reject_post(callback: CallbackQuery):
    if not await ensure_admin(callback):
        return

    try:
        user_id, user_msg_id = parse_user_message_ids(callback.data)
    except ValueError:
        await callback.answer("Некорректные данные кнопки.", show_alert=True)
        return

    await edit_post_message(callback.message, "❌ <b>Отклонено</b>")

    # Уведомление автора
    try:
        await bot.send_message(
            chat_id=user_id,
            text="😔 <b>К сожалению, ваша новость отклонена модератором.</b>",
            reply_to_message_id=user_msg_id
        )
    except Exception:
        logger.debug("Не удалось уведомить автора %s", user_id, exc_info=True)

    await callback.answer()


# === 4. ПЛАНИРОВЩИК ===
async def notify_admin_problem(job: dict, text: str) -> None:
    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=text,
            reply_to_message_id=job["admin_message_id"],
        )
    except Exception:
        logger.debug(
            "Не удалось отправить уведомление админу",
            exc_info=True,
        )


async def mark_job_missed(job: dict) -> None:
    updated = await update_job(job["id"], status="missed", retry_at=None)
    if not updated:
        return

    await edit_job_message(
        updated,
        missed_status_text(updated),
        get_scheduled_keyboard(updated["id"]),
    )

    await notify_admin_problem(
        updated,
        text=(
            "⚠️ <b>Пропущено время публикации</b>\n\n"
            "Пост был запланирован на "
            f"<b>{format_job_time(job_time(updated))}</b>, "
            "но бот в это время не работал.\n\n"
            "Откройте сообщение с постом: его можно опубликовать сейчас, "
            "перенести или отменить."
        ),
    )


async def publish_scheduled_job(job: dict) -> None:
    # Пост могли отменить, пока планировщик до него добирался.
    if not await find_job(job["id"]):
        return

    try:
        await publish_post(job)
    except Exception as exc:
        logger.exception("Не удалось опубликовать запланированный пост %s", job["id"])

        attempts = int(job.get("attempts", 0)) + 1
        if attempts >= MAX_PUBLISH_ATTEMPTS:
            updated = await update_job(
                job["id"],
                status="failed",
                attempts=attempts,
                retry_at=None,
                last_error=str(exc)[:300],
            )
            if updated:
                await edit_job_message(
                    updated,
                    failed_status_text(updated),
                    get_scheduled_keyboard(updated["id"]),
                )
                await notify_admin_problem(
                    updated,
                    text=(
                        "⚠️ <b>Не удалось опубликовать</b>\n\n"
                        "Пост был запланирован на "
                        f"<b>{format_job_time(job_time(updated))}</b>.\n\n"
                        "Откройте сообщение с постом: его можно опубликовать "
                        "сейчас, перенести или отменить."
                    ),
                )
        else:
            await update_job(
                job["id"],
                attempts=attempts,
                retry_at=(datetime.now(TZ) + RETRY_DELAY).isoformat(),
            )
        return

    removed = await remove_job(job["id"])
    if removed:
        await edit_job_message(
            job,
            "✅ <b>Опубликовано в канал!</b>\n\n🕓 По расписанию",
        )


async def scheduler_loop() -> None:
    logger.info("Планировщик запущен. Файл расписания: %s", SCHEDULE_FILE)

    while True:
        try:
            now = datetime.now(TZ)
            scheduled_jobs = await get_jobs()

            due_jobs = []
            for job in scheduled_jobs:
                if job_is_overdue(job, now):
                    await mark_job_missed(job)
                elif job_is_due(job, now):
                    due_jobs.append(job)

            for job in due_jobs:
                await publish_scheduled_job(job)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка в планировщике")

        await asyncio.sleep(SCHEDULER_INTERVAL)


# === ВЕБ-СЕРВЕР ДЛЯ RENDER ===
web_app = Flask(__name__)


@web_app.route("/")
def home():
    return "Бот работает, всё отлично!"


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))

    web_app.run(
        host="0.0.0.0",
        port=port
    )


async def main():
    jobs[:] = load_jobs()
    logger.info("Загружено запланированных публикаций: %d", len(jobs))

    scheduler_task = asyncio.create_task(scheduler_loop())

    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        try:
            await scheduler_task
        except asyncio.CancelledError:
            pass


# === ЗАПУСК ===
if __name__ == "__main__":
    Thread(target=run_web_server, daemon=True).start()

    print("Бот успешно запущен!")

    asyncio.run(main())
