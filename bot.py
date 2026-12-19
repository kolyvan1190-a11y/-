import asyncio
import json
import logging
import os
import re
import tempfile
import time
from datetime import date, datetime

from aiogram import Bot, Dispatcher, F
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
ADMIN_IDS = {6664994954}

PLANS = {
    "sub_1m": {"label": "1 месяц", "days": 30, "stars": 15},
    "sub_6m": {"label": "6 месяцев", "days": 180, "stars": 75},
    "sub_1y": {"label": "1 год", "days": 365, "stars": 140},
}

DONATE_AMOUNTS = [15, 30, 50, 100]
URL_RE = re.compile(r"https?://\S+")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
shazam = Shazam()

SHAZAM_SEM = asyncio.Semaphore(2)
DL_SEM = asyncio.Semaphore(3)
STORAGE_LOCK = asyncio.Lock()


# ================= ХРАНЕНИЕ ДАННЫХ =================
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def _load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {"users": {}, "subs": {}, "daily": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("users", {})
        data.setdefault("subs", {})
        data.setdefault("daily", {})
        return data
    except (json.JSONDecodeError, OSError):
        return {"users": {}, "subs": {}, "daily": {}}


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


def register_user(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    data = _load_data()
    uid = str(user.id)
    entry = data["users"].get(uid, {"downloads": 0})
    entry["username"] = user.username or ""
    entry["full_name"] = user.full_name or ""
    data["users"][uid] = entry
    _save_data(data)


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


async def inc_user_downloads(user_id: int) -> None:
    async with STORAGE_LOCK:
        data = _load_data()
        uid = str(user_id)
        entry = data["users"].setdefault(uid, {"downloads": 0})
        entry["downloads"] = int(entry.get("downloads", 0)) + 1
        _save_data(data)


# ================= КЛАВИАТУРЫ =================
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Подписка", callback_data="menu_sub")],
            [InlineKeyboardButton(text="💛 Поддержать автора", callback_data="menu_donate")],
            [InlineKeyboardButton(text="🎵 Shazam (справка)", callback_data="shazam_help")],
        ]
    )


# ================= СТАРТ И ТОП =================
@dp.message(CommandStart())
async def cmd_start(message: Message):
    register_user(message)
    await message.answer(
        "Привет! Кидай ссылку на видео/трек — скачаю.\n"
        "А если нужно узнать песню — отправь голосовое, кружок, видео или аудио.",
        reply_markup=main_menu_kb(),
    )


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
        lines.append(f"{i}. {name}{uname} — {cnt} шт. ({uid})")
    await message.answer("\n".join(lines), parse_mode="HTML")


# ================= МЕНЮ ПОДПИСКИ =================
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
    await cb.message.answer(
        "⭐ <b>Подписка без лимитов</b>\n\n"
        f"Статус: {status}\n"
        f"Без подписки действует лимит {DAILY_LIMIT} скачиваний в сутки.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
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


# ================= МЕНЮ ДОНАТОВ =================
@dp.callback_query(F.data == "menu_donate")
async def show_donate_menu(cb: CallbackQuery):
    buttons = [
        InlineKeyboardButton(text=f"{amt} ⭐", callback_data=f"donate:{amt}")
        for amt in DONATE_AMOUNTS
    ]
    await cb.message.answer(
        "💛 <b>Донаты</b>\n\n"
        "Очень благодарен за поддержку — @BaRaShKa_Be0 🙌\n"
        "Выбери сумму от 15 до 100 звёзд:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons[:2], buttons[2:]]),
        parse_mode="HTML",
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


# ================= ОПЛАТА TELEGRAM STARS =================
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
        await message.answer(
            "🙏 Спасибо за звёзды! Очень благодарен — @BaRaShKa_Be0 💛"
        )


# ================= АДМИН-КОМАНДЫ =================
@dp.message(Command("givesub"))
async def cmd_givesub(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 3:
        await message.answer("Формат: <code>/givesub user_id дни</code>", parse_mode="HTML")
        return
    try:
        uid = int(args[1])
        days = int(args[2])
        if days <= 0:
            raise ValueError
    except ValueError:
        await message.answer("ID и дни должны быть положительными числами.")
        return

    exp_ts = add_sub(uid, days)
    exp_str = datetime.fromtimestamp(exp_ts).strftime("%d.%m.%Y %H:%M")
    await message.answer(
        f"✅ Выдана подписка <code>{uid}</code> на {days} дн. (до {exp_str})",
        parse_mode="HTML",
    )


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
        f"🗑 Подписка у <code>{uid}</code> снята." if removed else f"ℹ️ У <code>{uid}</code> не было активной подписки.",
        parse_mode="HTML",
    )


# ================= SHAZAM =================
@dp.callback_query(F.data == "shazam_help")
async def shazam_help(cb: CallbackQuery):
    await cb.message.answer(
        "🎧 Отправь голосовое, кружок, видео или аудио — попробую определить трек."
    )
    await cb.answer()


@dp.message(F.voice | F.audio | F.video | F.video_note)
async def recognize_track(message: Message):
    register_user(message)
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
                await status_msg.edit_text(
                    "⚠️ Не удалось обработать файл (проверь наличие ffmpeg на Railway)."
                )
                return

    track = (out or {}).get("track")
    if not track:
        await status_msg.edit_text("😕 Трек не найден. Попробуй фрагмент подлиннее.")
        return

    artist = track.get("subtitle", "Неизвестен")
    title = track.get("title", "Неизвестно")
    await status_msg.edit_text(f"🎵 <b>{artist} — {title}</b>", parse_mode="HTML")


# ================= СКАЧИВАНИЕ МЕДИА =================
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


@dp.message(F.text.regexp(URL_RE))
async def handle_url(message: Message):
    register_user(message)
    uid = message.from_user.id
    match = URL_RE.search(message.text or "")
    if not match:
        return
    url = match.group(0)

    allowed, _ = await check_limit(uid)
    if not allowed:
        await message.answer(
            f"🚫 Лимит <b>{DAILY_LIMIT}</b> скачиваний на сегодня исчерпан.\n"
            "Нажми ⭐ Подписка, чтобы качать без лимитов.",
            reply_markup=main_menu_kb(),
            parse_mode="HTML",
        )
        return

    await consume_limit(uid)
    status = await message.answer("⏳ Качаю...")

    try:
        async with DL_SEM:
            with tempfile.TemporaryDirectory(dir=DOWNLOAD_DIR if os.path.exists(DOWNLOAD_DIR) else None) as tmpdir:
                file_path = await asyncio.to_thread(_download_yt_dlp, url, tmpdir)
                await message.answer_document(FSInputFile(file_path))
        await inc_user_downloads(uid)
        await status.delete()
    except Exception:
        await refund_limit(uid)
        await status.edit_text("⚠️ Не удалось скачать по ссылке.")


async def main():
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
