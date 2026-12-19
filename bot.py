import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import date, datetime

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from shazamio import Shazam
import yt_dlp

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9260089561:AAHa7zVTRqXN6AQRJ-dN7W67bIbt2BsQZAA") 
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")

DATA_FILE = os.getenv("SUBS_DATA_FILE", "subs_data.json")
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
DAILY_LIMIT = 20
OWNER_ID = 6664994954
ADMIN_IDS = {OWNER_ID}
START_TIME = time.time()

PLANS = {
    "sub_1m": {"label": "1 месяц", "days": 30, "stars": 15},
    "sub_6m": {"label": "6 месяцев", "days": 180, "stars": 75},
    "sub_1y": {"label": "1 год", "days": 365, "stars": 140},
}

DONATE_AMOUNTS = [15, 30, 50, 100]
URL_RE = re.compile(r"https?://\S+")
USER_LINE_RE = re.compile(
    r"^\s*\d+\.\s*(.+?)\s*\((@[^)]+|без юзернейма)\)\s*[—-]\s*(\d+)\s*$"
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
shazam = Shazam()

SHAZAM_SEM = asyncio.Semaphore(2)
DL_SEM = asyncio.Semaphore(3)
STORAGE_LOCK = asyncio.Lock()

MEDIA_CACHE: dict[str, dict] = {}
USER_STATES: dict[int, dict] = {}
PENDING_BROADCASTS: dict[str, dict] = {}


# ================= ХРАНЕНИЕ ДАННЫХ =================
def is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


def _load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {
            "users": {},
            "subs": {},
            "daily": {},
            "admins": [],
            "settings": {"notify_new": False, "maintenance": False},
            "counters": {"videos": 0, "audios": 0, "renames": 0},
        }
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        data = {}

    data.setdefault("users", {})
    data.setdefault("subs", {})
    data.setdefault("daily", {})
    data.setdefault("admins", [])
    data.setdefault("settings", {})
    data["settings"].setdefault("notify_new", False)
    data["settings"].setdefault("maintenance", False)
    data.setdefault("counters", {})
    data["counters"].setdefault("videos", 0)
    data["counters"].setdefault("audios", 0)
    data["counters"].setdefault("renames", 0)
    return data


def _save_data(data: dict) -> None:
    directory = os.path.dirname(os.path.abspath(DATA_FILE)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".subs_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, DATA_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def get_all_admin_ids(data: dict | None = None) -> set[int]:
    d = data or _load_data()
    extra = {int(x) for x in d.get("admins", []) if str(x).isdigit()}
    return set(ADMIN_IDS) | extra


def is_admin(user_id: int) -> bool:
    return user_id in get_all_admin_ids()


async def register_user(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    uid = str(user.id)
    now_ts = time.time()
    notify_admins = False

    async with STORAGE_LOCK:
        data = _load_data()
        is_new = uid not in data["users"]
        entry = data["users"].get(uid, {"downloads": 0})
        entry["username"] = user.username or ""
        entry["full_name"] = user.full_name or ""
        entry["last_seen"] = now_ts
        if is_new:
            entry["joined_at"] = now_ts
        data["users"][uid] = entry
        _save_data(data)
        notify_admins = bool(data["settings"].get("notify_new")) and is_new

    if notify_admins:
        uname = f"@{user.username}" if user.username else "без юзернейма"
        text = f"🆕 Новый пользователь: {user.full_name or 'Без имени'} ({uname}) — <code>{user.id}</code>"
        for aid in get_all_admin_ids():
            try:
                await bot.send_message(aid, text, parse_mode="HTML")
            except Exception:
                pass


def is_maintenance() -> bool:
    return bool(_load_data()["settings"].get("maintenance"))


def has_active_sub(user_id: int) -> bool:
    exp = _load_data()["subs"].get(str(user_id), 0)
    return float(exp) > time.time()


def get_sub_expiry(user_id: int) -> float:
    return float(_load_data()["subs"].get(str(user_id), 0))


def add_sub(user_id: int, days: int) -> float:
    data = _load_data()
    uid = str(user_id)
    now = time.time()
    current_exp = max(float(data["subs"].get(uid, 0)), now)
    new_exp = current_exp + days * 86400
    data["subs"][uid] = new_exp
    _save_data(data)
    return new_exp


def remove_sub(user_id: int) -> bool:
    data = _load_data()
    existed = data["subs"].pop(str(user_id), None) is not None
    if existed:
        _save_data(data)
    return existed


def _get_today_record(data: dict, user_id: int) -> dict:
    uid = str(user_id)
    today = str(date.today())
    rec = data["daily"].get(uid)
    if not rec or rec.get("date") != today:
        return {"date": today, "count": 0}
    return {"date": today, "count": int(rec.get("count", 0))}


async def check_limit(user_id: int) -> tuple[bool, int]:
    async with STORAGE_LOCK:
        if is_admin(user_id) or has_active_sub(user_id):
            return True, -1
        data = _load_data()
        rec = _get_today_record(data, user_id)
        if rec["count"] >= DAILY_LIMIT:
            return False, 0
        return True, DAILY_LIMIT - rec["count"]


async def consume_limit(user_id: int) -> int:
    async with STORAGE_LOCK:
        if is_admin(user_id) or has_active_sub(user_id):
            return -1
        data = _load_data()
        rec = _get_today_record(data, user_id)
        rec["count"] += 1
        data["daily"][str(user_id)] = rec
        _save_data(data)
        return max(0, DAILY_LIMIT - rec["count"])


async def refund_limit(user_id: int) -> None:
    async with STORAGE_LOCK:
        if is_admin(user_id) or has_active_sub(user_id):
            return
        data = _load_data()
        rec = _get_today_record(data, user_id)
        if rec["count"] > 0:
            rec["count"] -= 1
            data["daily"][str(user_id)] = rec
            _save_data(data)


async def inc_counter(field: str, user_id: int | None = None) -> None:
    async with STORAGE_LOCK:
        data = _load_data()
        data["counters"][field] = int(data["counters"].get(field, 0)) + 1
        if user_id is not None:
            uid = str(user_id)
            entry = data["users"].setdefault(uid, {"downloads": 0})
            entry["downloads"] = int(entry.get("downloads", 0)) + 1
        _save_data(data)


def format_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    days, s = divmod(s, 86400)
    hours, s = divmod(s, 3600)
    mins, secs = divmod(s, 60)
    if days:
        return f"{days}д {hours}ч {mins}м"
    return f"{hours}ч {mins}м {secs}с"


def dir_stats(path: str) -> tuple[int, int]:
    if not os.path.exists(path):
        return 0, 0
    count = 0
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            fp = os.path.join(root, name)
            try:
                total += os.path.getsize(fp)
                count += 1
            except OSError:
                pass
    return count, total


# ================= КЛАВИАТУРЫ И НАВИГАЦИЯ =================
def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="⭐ Подписка", callback_data="menu_sub")],
        [InlineKeyboardButton(text="💛 Поддержать автора", callback_data="menu_donate")],
        [InlineKeyboardButton(text="🎵 Shazam", callback_data="shazam_help")],
        [InlineKeyboardButton(text="💬 Поддержка", callback_data="support_start")],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="menu_admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")]]
    )


def video_actions_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎵 Вытащить звук", callback_data=f"mp3:{token}")]
        ]
    )


def audio_actions_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"rename:{token}")]
        ]
    )


def main_menu_text(user_id: int) -> str:
    if is_admin(user_id):
        status = "👑 Админ (без лимитов)"
    elif has_active_sub(user_id):
        exp = datetime.fromtimestamp(get_sub_expiry(user_id)).strftime("%d.%m.%Y %H:%M")
        status = f"✅ Подписка до <b>{exp}</b>"
    else:
        status = f"🆓 Лимит: <b>{DAILY_LIMIT}</b> скачиваний/сутки"

    maint = "\n🚧 <b>Включён режим техработ</b>" if is_maintenance() else ""
    return (
        "🎬 <b>Главное меню</b>\n"
        f"Статус: {status}{maint}\n\n"
        "Кидай ссылку на видео/трек — скачаю.\n"
        "Или отправь голосовое, кружок, видео или аудио — определю трек."
    )


async def safe_edit(cb: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await cb.message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await cb.message.answer(text, reply_markup=reply_markup, parse_mode="HTML")


# ================= СТАРТ, ОТМЕНА, ПОДДЕРЖКА =================
@dp.message(CommandStart())
async def cmd_start(message: Message):
    USER_STATES.pop(message.from_user.id, None)
    await register_user(message)
    await message.answer(
        main_menu_text(message.from_user.id),
        reply_markup=main_menu_kb(message.from_user.id),
        parse_mode="HTML",
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    existed = USER_STATES.pop(message.from_user.id, None) is not None
    await message.answer(
        "✅ Текущий режим отменён." if existed else "Активных режимов нет.",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@dp.callback_query(F.data == "menu_main")
async def cb_menu_main(cb: CallbackQuery):
    uid = cb.from_user.id
    await safe_edit(cb, main_menu_text(uid), main_menu_kb(uid))
    await cb.answer()


@dp.callback_query(F.data == "shazam_help")
async def cb_shazam_help(cb: CallbackQuery):
    await safe_edit(
        cb,
        "🎧 <b>Shazam</b>\n\n"
        "Просто отправь в чат голосовое, кружок, видео или аудиофайл — "
        "попробую распознать трек.",
        back_to_main_kb(),
    )
    await cb.answer()


@dp.callback_query(F.data == "support_start")
async def cb_support_start(cb: CallbackQuery):
    USER_STATES[cb.from_user.id] = {"mode": "support"}
    await safe_edit(
        cb,
        "💬 <b>Поддержка</b>\n\n"
        "Напиши одним сообщением свой вопрос или проблему — передам админам.\n"
        "Для отмены отправь <code>/cancel</code>.",
        back_to_main_kb(),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("reply_user:"))
async def cb_reply_user(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    target_id = int(cb.data.split(":", 1)[1])
    USER_STATES[cb.from_user.id] = {"mode": "admin_reply", "target_id": target_id}
    await cb.message.answer(
        f"✍️ Напиши ответ пользователю <code>{target_id}</code> (или <code>/cancel</code>).",
        parse_mode="HTML",
    )
    await cb.answer()


@dp.callback_query(F.data == "menu_admin")
async def cb_menu_admin(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    data = _load_data()
    text = (
        "🛠 <b>Админ-панель</b>\n\n"
        f"👥 Юзеров в базе: <b>{len(data['users'])}</b>\n"
        f"⭐ Активных записей подписок: <b>{len(data['subs'])}</b>\n\n"
        "Команды:\n"
        "• <code>/stats</code>, <code>/status</code>, <code>/admins</code>\n"
        "• <code>/users</code>, <code>/userinfo</code>, <code>/top</code>\n"
        "• <code>/export</code>, <code>/importusers</code>, <code>/clean</code>\n"
        "• <code>/msg id текст</code>, <code>/broadcast</code>, <code>/broadcast_slow</code>\n"
        "• <code>/givesub</code>, <code>/removesub</code>\n"
        "• <code>/notify_new</code>, <code>/maintenance</code>, <code>/cleanup_tmp</code>\n"
        "• <code>/addadmin</code>, <code>/deladmin</code> (только владелец)"
    )
    await safe_edit(cb, text, back_to_main_kb())
    await cb.answer()


# ================= ПОДПИСКИ И ДОНАТЫ (TELEGRAM STARS) =================
@dp.callback_query(F.data == "menu_sub")
async def show_sub_menu(cb: CallbackQuery):
    uid = cb.from_user.id
    if is_admin(uid):
        status = "👑 Админ (без лимитов)"
    elif has_active_sub(uid):
        exp = datetime.fromtimestamp(get_sub_expiry(uid)).strftime("%d.%m.%Y %H:%M")
        status = f"✅ Активна до <b>{exp}</b>"
    else:
        _, left = await check_limit(uid)
        status = f"❌ Не активна (осталось <b>{left}/{DAILY_LIMIT}</b> на сегодня)"

    rows = [
        [
            InlineKeyboardButton(
                text=f"{plan['label']} — {plan['stars']} ⭐",
                callback_data=f"buy:{key}",
            )
        ]
        for key, plan in PLANS.items()
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")])

    await safe_edit(
        cb,
        "⭐ <b>Подписка без лимитов</b>\n\n"
        f"Статус: {status}\n"
        f"Без подписки действует лимит {DAILY_LIMIT} скачиваний в сутки.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def send_sub_invoice(cb: CallbackQuery):
    plan_key = cb.data.split(":", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan:
        await cb.answer("Тариф не найден", show_alert=True)
        return
    await cb.message.answer_invoice(
        title=f"Подписка на {plan['label']}",
        description=f"Безлимитные скачивания на {plan['days']} дн.",
        payload=f"sub:{plan_key}:{cb.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=plan["label"], amount=plan["stars"])],
    )
    await cb.answer()


@dp.callback_query(F.data == "menu_donate")
async def show_donate_menu(cb: CallbackQuery):
    buttons = [
        InlineKeyboardButton(text=f"{amt} ⭐", callback_data=f"donate:{amt}")
        for amt in DONATE_AMOUNTS
    ]
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            buttons[:2],
            buttons[2:],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")],
        ]
    )
    await safe_edit(
        cb,
        "💛 <b>Донаты</b>\n\n"
        "Очень благодарен за поддержку — @BaRaShKa_Be0 🙌\n"
        "Выбери сумму от 15 до 100 звёзд:",
        kb,
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("donate:"))
async def send_donate_invoice(cb: CallbackQuery):
    try:
        amount = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer("Некорректная сумма", show_alert=True)
        return
    if amount not in DONATE_AMOUNTS:
        await cb.answer("Недоступная сумма", show_alert=True)
        return
    await cb.message.answer_invoice(
        title="Поддержка автора",
        description="Очень благодарен за поддержку — @BaRaShKa_Be0",
        payload=f"donate:{amount}:{cb.from_user.id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"Донат {amount} ⭐", amount=amount)],
    )
    await cb.answer()


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    payload = query.invoice_payload.split(":")
    if query.currency != "XTR" or len(payload) < 3:
        await query.answer(ok=False, error_message="Некорректный платёж.")
        return
    kind, item = payload[0], payload[1]
    if kind == "sub":
        plan = PLANS.get(item)
        if not plan or query.total_amount != plan["stars"]:
            await query.answer(ok=False, error_message="Сумма тарифа изменилась.")
            return
    elif kind == "donate":
        if not item.isdigit() or int(item) not in DONATE_AMOUNTS or query.total_amount != int(item):
            await query.answer(ok=False, error_message="Некорректная сумма доната.")
            return
    else:
        await query.answer(ok=False, error_message="Неизвестный тип платежа.")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    parts = message.successful_payment.invoice_payload.split(":")
    if len(parts) < 2:
        return
    if parts[0] == "sub" and parts[1] in PLANS:
        plan = PLANS[parts[1]]
        exp_ts = add_sub(message.from_user.id, plan["days"])
        exp_str = datetime.fromtimestamp(exp_ts).strftime("%d.%m.%Y %H:%M")
        await message.answer(
            f"🎉 Подписка на <b>{plan['label']}</b> активирована до <b>{exp_str}</b>!",
            parse_mode="HTML",
        )
    elif parts[0] == "donate":
        await message.answer("🙏 Спасибо за звёзды! Очень благодарен — @BaRaShKa_Be0 💛")


# ================= АДМИН-КОМАНДЫ =================
@dp.message(Command("addadmin"))
async def cmd_addadmin(message: Message):
    if not is_owner(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Формат: <code>/addadmin user_id</code>", parse_mode="HTML")
        return
    uid = int(args[1])
    async with STORAGE_LOCK:
        data = _load_data()
        if uid not in data["admins"] and uid != OWNER_ID:
            data["admins"].append(uid)
            _save_data(data)
    await message.answer(f"👑 Админ <code>{uid}</code> добавлен.", parse_mode="HTML")


@dp.message(Command("deladmin"))
async def cmd_deladmin(message: Message):
    if not is_owner(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Формат: <code>/deladmin user_id</code>", parse_mode="HTML")
        return
    uid = int(args[1])
    async with STORAGE_LOCK:
        data = _load_data()
        if uid in data["admins"]:
            data["admins"].remove(uid)
            _save_data(data)
    await message.answer(f"🗑 Админ <code>{uid}</code> удалён.", parse_mode="HTML")


@dp.message(Command("admins"))
async def cmd_admins(message: Message):
    if not is_admin(message.from_user.id):
        return
    data = _load_data()
    lines = ["👑 <b>Администраторы:</b>", f"• <code>{OWNER_ID}</code> (главный)"]
    for aid in data.get("admins", []):
        lines.append(f"• <code>{aid}</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    data = _load_data()
    users = data.get("users", {})
    now = time.time()
    active_24h = sum(1 for u in users.values() if now - float(u.get("last_seen", 0)) <= 86400)
    active_7d = sum(1 for u in users.values() if now - float(u.get("last_seen", 0)) <= 7 * 86400)
    cnt = data.get("counters", {})
    text = (
        "📊 <b>Статистика базы</b>\n\n"
        f"👥 Всего юзеров: <b>{len(users)}</b>\n"
        f"🟢 Активны за 24ч: <b>{active_24h}</b>\n"
        f"🟡 Активны за 7д: <b>{active_7d}</b>\n"
        f"🎬 Скачано видео: <b>{cnt.get('videos', 0)}</b>\n"
        f"🎵 Извлечено аудио: <b>{cnt.get('audios', 0)}</b>\n"
        f"✏️ Переименований: <b>{cnt.get('renames', 0)}</b>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("status"))
async def cmd_status(message: Message):
    if not is_admin(message.from_user.id):
        return
    data = _load_data()
    files_cnt, bytes_cnt = dir_stats(DOWNLOAD_DIR)
    mb = bytes_cnt / (1024 * 1024)
    maint = "ВКЛ" if data["settings"].get("maintenance") else "ВЫКЛ"
    notify = "ВКЛ" if data["settings"].get("notify_new") else "ВЫКЛ"
    text = (
        "🩺 <b>Статус бота</b>\n\n"
        f"⏱ Аптайм: <b>{format_uptime(time.time() - START_TIME)}</b>\n"
        f"🚧 Техработы: <b>{maint}</b>\n"
        f"🆕 Уведомления о новых: <b>{notify}</b>\n"
        f"👥 Юзеров: <b>{len(data['users'])}</b> | Админов: <b>{len(get_all_admin_ids(data))}</b>\n"
        f"🗂 Временных файлов: <b>{files_cnt}</b> ({mb:.2f} МБ)\n"
        f"🧠 Кэш медиа: <b>{len(MEDIA_CACHE)}</b>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("users"))
async def cmd_users(message: Message):
    if not is_admin(message.from_user.id):
        return
    data = _load_data()
    users = data.get("users", {})
    if not users:
        await message.answer("Список пользователей пуст.")
        return
    lines = [f"👥 Всего пользователей: <b>{len(users)}</b>", ""]
    for i, (uid, info) in enumerate(users.items(), start=1):
        name = info.get("full_name") or "Без имени"
        uname = f"@{info['username']}" if info.get("username") else "без юзернейма"
        lines.append(f"{i}. {name} ({uname}) — <code>{uid}</code>")
    text = "\n".join(lines)
    for start in range(0, len(text), 3800):
        await message.answer(text[start : start + 3800], parse_mode="HTML")


@dp.message(Command("top"))
async def cmd_top(message: Message):
    data = _load_data()
    users = sorted(
        data["users"].items(),
        key=lambda kv: int(kv[1].get("downloads", 0)),
        reverse=True,
    )[:10]
    if not users:
        await message.answer("Пока пусто.")
        return
    lines = ["🏆 <b>Топ-10 по скачиваниям:</b>", ""]
    for i, (uid, info) in enumerate(users, start=1):
        name = info.get("full_name") or uid
        uname = f" (@{info['username']})" if info.get("username") else ""
        cnt = int(info.get("downloads", 0))
        lines.append(f"{i}. {name}{uname} — {cnt} шт. (<code>{uid}</code>)")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("userinfo"))
async def cmd_userinfo(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Формат: <code>/userinfo id_или_@username</code>", parse_mode="HTML")
        return
    query = args[1].strip().lstrip("@").lower()
    data = _load_data()
    found_uid = None
    found_info = None
    for uid, info in data["users"].items():
        if uid == query or (info.get("username") or "").lower() == query:
            found_uid, found_info = uid, info
            break
    if not found_info:
        await message.answer("Пользователь не найден.")
        return
    sub_exp = float(data["subs"].get(found_uid, 0))
    sub_str = (
        datetime.fromtimestamp(sub_exp).strftime("%d.%m.%Y %H:%M")
        if sub_exp > time.time()
        else "нет"
    )
    uname = f"@{found_info['username']}" if found_info.get("username") else "нет"
    text = (
        "🪪 <b>Карточка пользователя</b>\n\n"
        f"ID: <code>{found_uid}</code>\n"
        f"Имя: <b>{found_info.get('full_name') or 'Без имени'}</b>\n"
        f"Username: {uname}\n"
        f"Скачиваний: <b>{found_info.get('downloads', 0)}</b>\n"
        f"Подписка: <b>{sub_str}</b>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("export"))
async def cmd_export(message: Message):
    if not is_admin(message.from_user.id):
        return
    data = _load_data()
    with tempfile.TemporaryDirectory() as tmpdir:
        path = os.path.join(tmpdir, "users_backup.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        await message.answer_document(FSInputFile(path), caption="📦 Бэкап базы пользователей")


@dp.message(Command("importusers"))
async def cmd_importusers(message: Message):
    if not is_admin(message.from_user.id):
        return
    raw_args = (message.text or "").split(maxsplit=1)
    src = ""
    if message.reply_to_message and message.reply_to_message.text:
        src = message.reply_to_message.text
    elif len(raw_args) > 1:
        src = raw_args[1]
    if not src:
        await message.answer(
            "Сделай реплай на список юзеров или передай текст после <code>/importusers</code>.",
            parse_mode="HTML",
        )
        return
    imported = 0
    async with STORAGE_LOCK:
        data = _load_data()
        for line in src.splitlines():
            m = USER_LINE_RE.match(line.strip())
            if not m:
                continue
            full_name, uname_raw, uid = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            username = "" if "без юзернейма" in uname_raw else uname_raw.lstrip("@")
            entry = data["users"].setdefault(uid, {"downloads": 0})
            entry["full_name"] = full_name
            entry["username"] = username
            imported += 1
        _save_data(data)
    await message.answer(f"✅ Импортировано пользователей: <b>{imported}</b>", parse_mode="HTML")


@dp.message(Command("clean"))
async def cmd_clean(message: Message):
    if not is_admin(message.from_user.id):
        return
    status = await message.answer("🧹 Проверяю базу...")
    data = _load_data()
    uids = list(data["users"].keys())
    removed = 0
    for uid_str in uids:
        uid_int = int(uid_str)
        if is_admin(uid_int):
            continue
        try:
            await bot.send_chat_action(uid_int, "typing")
        except TelegramForbiddenError:
            data["users"].pop(uid_str, None)
            removed += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    if removed:
        async with STORAGE_LOCK:
            fresh = _load_data()
            for uid_str in list(fresh["users"].keys()):
                if uid_str not in data["users"]:
                    fresh["users"].pop(uid_str, None)
            _save_data(fresh)
    await status.edit_text(f"🧹 Очистка завершена. Удалено недоступных: <b>{removed}</b>", parse_mode="HTML")


@dp.message(Command("msg"))
async def cmd_msg(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: <code>/msg user_id текст</code>", parse_mode="HTML")
        return
    uid = int(parts[1])
    text = parts[2].strip()
    try:
        await bot.send_message(uid, text)
        await message.answer(f"✅ Отправлено пользователю <code>{uid}</code>.", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"⚠️ Не удалось отправить: <code>{e}</code>", parse_mode="HTML")


@dp.message(Command("givesub"))
async def cmd_givesub(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 3 or not args[1].isdigit() or not args[2].isdigit():
        await message.answer("Формат: <code>/givesub user_id дни</code>", parse_mode="HTML")
        return
    uid, days = int(args[1]), int(args[2])
    exp_ts = add_sub(uid, days)
    exp_str = datetime.fromtimestamp(exp_ts).strftime("%d.%m.%Y %H:%M")
    await message.answer(f"✅ Выдана подписка <code>{uid}</code> на {days} дн. (до {exp_str})", parse_mode="HTML")


@dp.message(Command("removesub"))
async def cmd_removesub(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].lstrip("-").isdigit():
        await message.answer("Формат: <code>/removesub user_id</code>", parse_mode="HTML")
        return
    uid = int(args[1])
    removed = remove_sub(uid)
    await message.answer(
        f"🗑 Подписка у <code>{uid}</code> снята." if removed else f"ℹ️ У <code>{uid}</code> не было подписки.",
        parse_mode="HTML",
    )


@dp.message(Command("notify_new"))
async def cmd_notify_new(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with STORAGE_LOCK:
        data = _load_data()
        val = not bool(data["settings"].get("notify_new"))
        data["settings"]["notify_new"] = val
        _save_data(data)
    await message.answer(f"🆕 Уведомления о новых юзерах: <b>{'ВКЛ' if val else 'ВЫКЛ'}</b>", parse_mode="HTML")


@dp.message(Command("maintenance"))
async def cmd_maintenance(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with STORAGE_LOCK:
        data = _load_data()
        val = not bool(data["settings"].get("maintenance"))
        data["settings"]["maintenance"] = val
        _save_data(data)
    await message.answer(f"🚧 Режим техработ: <b>{'ВКЛ' if val else 'ВЫКЛ'}</b>", parse_mode="HTML")


@dp.message(Command("cleanup_tmp"))
async def cmd_cleanup_tmp(message: Message):
    if not is_admin(message.from_user.id):
        return
    MEDIA_CACHE.clear()
    removed = 0
    if os.path.exists(DOWNLOAD_DIR):
        for entry in os.listdir(DOWNLOAD_DIR):
            p = os.path.join(DOWNLOAD_DIR, entry)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
                removed += 1
            except OSError:
                pass
    await message.answer(f"🧹 Кэш очищен, удалено объектов: <b>{removed}</b>", parse_mode="HTML")


async def _prepare_broadcast(message: Message, delay: float) -> None:
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        USER_STATES[message.from_user.id] = {"mode": "broadcast", "delay": delay}
        await message.answer("✍️ Введи текст рассылки (или <code>/cancel</code>).", parse_mode="HTML")
        return
    token = uuid.uuid4().hex[:10]
    PENDING_BROADCASTS[token] = {"text": parts[1].strip(), "delay": delay, "admin_id": message.from_user.id}
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🚀 Отправить всем", callback_data=f"bc_go:{token}"),
                InlineKeyboardButton(text="🧪 Тест мне", callback_data=f"bc_test:{token}"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"bc_cancel:{token}")],
        ]
    )
    await message.answer(
        f"📣 <b>Предпросмотр рассылки</b> (пауза {delay}с):\n\n{parts[1].strip()}",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message):
    await _prepare_broadcast(message, 0.05)


@dp.message(Command("broadcast_slow"))
async def cmd_broadcast_slow(message: Message):
    await _prepare_broadcast(message, 0.25)


@dp.callback_query(F.data.startswith("bc_test:"))
async def cb_bc_test(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    item = PENDING_BROADCASTS.get(token)
    if not item:
        await cb.answer("Рассылка устарела", show_alert=True)
        return
    await bot.send_message(cb.from_user.id, item["text"])
    await cb.answer("Тест отправлен")


@dp.callback_query(F.data.startswith("bc_cancel:"))
async def cb_bc_cancel(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    PENDING_BROADCASTS.pop(token, None)
    await cb.message.edit_text("❌ Рассылка отменена.")
    await cb.answer()


@dp.callback_query(F.data.startswith("bc_go:"))
async def cb_bc_go(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    item = PENDING_BROADCASTS.pop(token, None)
    if not item:
        await cb.answer("Рассылка устарела", show_alert=True)
        return
    await cb.message.edit_text("📣 Рассылка запущена...")
    data = _load_data()
    ok = fail = 0
    for uid_str in list(data["users"].keys()):
        try:
            await bot.send_message(int(uid_str), item["text"])
            ok += 1
            await asyncio.sleep(item["delay"])
        except Exception:
            fail += 1
    await cb.message.edit_text(f"📣 Рассылка завершена: ✅ {ok} / ❌ {fail}")
    await cb.answer()


# ================= SHAZAM =================
@dp.message(F.voice | F.audio | F.video | F.video_note)
async def recognize_track(message: Message):
    await register_user(message)
    if is_maintenance() and not is_admin(message.from_user.id):
        await message.answer("🚧 Бот на технических работах.")
        return
    media = message.voice or message.audio or message.video or message.video_note
    status_msg = await message.answer("🎧 Слушаю и ищу трек...")
    async with SHAZAM_SEM:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "input_media")
            try:
                tg_file = await message.bot.get_file(media.file_id)
                await message.bot.download_file(tg_file.file_path, destination=file_path)
                out = await shazam.recognize(file_path)
            except Exception:
                await status_msg.edit_text("⚠️ Не удалось обработать файл (проверь ffmpeg на Railway).")
                return
    track = (out or {}).get("track")
    if not track:
        await status_msg.edit_text("😕 Трек не найден. Попробуй фрагмент подлиннее.")
        return
    await status_msg.edit_text(
        f"🎵 <b>{track.get('subtitle', 'Неизвестен')} — {track.get('title', 'Неизвестно')}</b>",
        parse_mode="HTML",
    )


# ================= СКАЧИВАНИЕ, MP3 И ПЕРЕИМЕНОВАНИЕ =================
def _download_yt_dlp(url: str, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "mp4/best",
        "noplaylist": True,
        "quiet": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
        if not os.path.exists(path):
            files = [os.path.join(out_dir, f) for f in os.listdir(out_dir)]
            if not files:
                raise FileNotFoundError("Файл не скачался")
            path = max(files, key=os.path.getmtime)
        return path


def _download_audio_mp3(url: str, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        base = os.path.splitext(ydl.prepare_filename(info))[0]
        mp3_path = base + ".mp3"
        if os.path.exists(mp3_path):
            return mp3_path
        files = [os.path.join(out_dir, f) for f in os.listdir(out_dir)]
        if not files:
            raise FileNotFoundError("Аудио не скачалось")
        return max(files, key=os.path.getmtime)


@dp.callback_query(F.data.startswith("mp3:"))
async def cb_extract_mp3(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    item = MEDIA_CACHE.get(token)
    if not item:
        await cb.answer("Ссылка устарела, кинь видео заново", show_alert=True)
        return
    await cb.answer("🎧 Вытаскиваю звук...")
    status = await cb.message.answer("⏳ Конвертирую в MP3...")
    try:
        async with DL_SEM:
            with tempfile.TemporaryDirectory(dir=DOWNLOAD_DIR if os.path.exists(DOWNLOAD_DIR) else None) as tmpdir:
                mp3_path = await asyncio.to_thread(_download_audio_mp3, item["url"], tmpdir)
                audio_token = uuid.uuid4().hex[:12]
                MEDIA_CACHE[audio_token] = {"url": item["url"], "title": "audio"}
                await cb.message.answer_audio(
                    FSInputFile(mp3_path),
                    reply_markup=audio_actions_kb(audio_token),
                )
        await inc_counter("audios")
        await status.delete()
    except Exception:
        await status.edit_text("⚠️ Не удалось вытащить звук (проверь ffmpeg на Railway).")


@dp.callback_query(F.data.startswith("rename:"))
async def cb_rename_audio(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    if token not in MEDIA_CACHE:
        await cb.answer("Аудио устарело", show_alert=True)
        return
    USER_STATES[cb.from_user.id] = {"mode": "rename_audio", "token": token}
    await cb.message.answer("✏️ Введи новое название трека (или <code>/cancel</code>).", parse_mode="HTML")
    await cb.answer()


# ================= СОСТОЯНИЯ И ССЫЛКИ =================
@dp.message(F.text)
async def handle_text(message: Message):
    uid = message.from_user.id
    text = (message.text or "").strip()
    await register_user(message)

    state = USER_STATES.get(uid)
    if state:
        mode = state.get("mode")
        if mode == "support":
            USER_STATES.pop(uid, None)
            uname = f"@{message.from_user.username}" if message.from_user.username else "без юзернейма"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="↩️ Ответить", callback_data=f"reply_user:{uid}")]]
            )
            for aid in get_all_admin_ids():
                try:
                    await bot.send_message(
                        aid,
                        f"💬 Обращение от {message.from_user.full_name or 'Юзер'} ({uname}, <code>{uid}</code>):\n\n{text}",
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            await message.answer("✅ Отправлено в поддержку.")
            return

        if mode == "admin_reply" and is_admin(uid):
            USER_STATES.pop(uid, None)
            target_id = state["target_id"]
            try:
                await bot.send_message(target_id, f"💬 Ответ поддержки:\n\n{text}")
                await message.answer("✅ Ответ отправлен.")
            except Exception as e:
                await message.answer(f"⚠️ Ошибка: <code>{e}</code>", parse_mode="HTML")
            return

        if mode == "broadcast" and is_admin(uid):
            USER_STATES.pop(uid, None)
            message.text = f"/broadcast {text}"
            await _prepare_broadcast(message, state.get("delay", 0.05))
            return

        if mode == "rename_audio":
            USER_STATES.pop(uid, None)
            item = MEDIA_CACHE.get(state["token"])
            if not item:
                await message.answer("⚠️ Аудио устарело, вытащи звук заново.")
                return
            clean_name = re.sub(r'[\\/:*?"<>|]+', "_", text)[:80] or "track"
            status = await message.answer("⏳ Переименовываю...")
            try:
                async with DL_SEM:
                    with tempfile.TemporaryDirectory(dir=DOWNLOAD_DIR if os.path.exists(DOWNLOAD_DIR) else None) as tmpdir:
                        src_mp3 = await asyncio.to_thread(_download_audio_mp3, item["url"], tmpdir)
                        dst_mp3 = os.path.join(tmpdir, f"{clean_name}.mp3")
                        os.replace(src_mp3, dst_mp3)
                        await message.answer_audio(FSInputFile(dst_mp3), title=clean_name)
                await inc_counter("renames")
                await status.delete()
            except Exception:
                await status.edit_text("⚠️ Не удалось переименовать трек.")
            return

    if is_maintenance() and not is_admin(uid):
        await message.answer("🚧 Бот на технических работах.")
        return

    match = URL_RE.search(text)
    if not match:
        return
    url = match.group(0)

    allowed, _ = await check_limit(uid)
    if not allowed:
        await message.answer(
            f"🚫 Лимит <b>{DAILY_LIMIT}</b> скачиваний на сегодня исчерпан.\n"
            "Нажми ⭐ Подписка, чтобы качать без лимитов.",
            reply_markup=main_menu_kb(uid),
            parse_mode="HTML",
        )
        return

    await consume_limit(uid)
    status = await message.answer("⏳ Качаю...")
    try:
        async with DL_SEM:
            with tempfile.TemporaryDirectory(dir=DOWNLOAD_DIR if os.path.exists(DOWNLOAD_DIR) else None) as tmpdir:
                file_path = await asyncio.to_thread(_download_yt_dlp, url, tmpdir)
                token = uuid.uuid4().hex[:12]
                MEDIA_CACHE[token] = {"url": url, "uid": uid}
                if len(MEDIA_CACHE) > 500:
                    MEDIA_CACHE.pop(next(iter(MEDIA_CACHE)))

                if file_path.lower().endswith((".mp4", ".mov", ".mkv", ".webm")):
                    await message.answer_video(
                        FSInputFile(file_path),
                        supports_streaming=True,
                        reply_markup=video_actions_kb(token),
                    )
                else:
                    await message.answer_document(
                        FSInputFile(file_path),
                        reply_markup=video_actions_kb(token),
                    )
        await inc_counter("videos", uid)
        await status.delete()
    except Exception:
        await refund_limit(uid)
        await status.edit_text("⚠️ Не удалось скачать по ссылке.")


async def main():
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
