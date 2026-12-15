import asyncio
import json
import os
import re
import shutil
import time
from urllib.parse import quote
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
import yt_dlp

# Вставь свой токен бота в кавычки
BOT_TOKEN = "9260089561:AAHa7zVTRqXN6AQRJ-dN7W67bIbt2BsQZAA"

# Главный админ (твой числовой Telegram ID) — только он может добавлять/снимать других админов
OWNER_ID = 6664994954

# Стартовый список админов (туда можно сразу вписать себя и кента, а дальше рулить через /addadmin и /deladmin)
INITIAL_ADMIN_IDS = [0]

USERS_FILE = "users.json"
STATS_FILE = "stats.json"
ADMINS_FILE = "admins.json"
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "cookies.txt")
START_TIME = time.time()

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

video_links = {}
audio_files = {}
waiting_rename = {}
waiting_broadcast = {}  # user_id -> {"mode": "normal" | "slow"}
pending_broadcasts = {}  # draft_id -> {"text": str, "mode": "normal" | "slow"}
waiting_import = set()
waiting_support = set()  # user_ids, ожидающие текст обращения/предложки
waiting_reply = {}  # admin_id -> target_user_id
maintenance_mode = False
notify_new_users = True

URL_REGEX = r"https?://[^\s]+"
YOUTUBE_REGEX = r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/[^\s]+"


def load_json(path: str, default):
    if not os.path.exists(path):
        return json.loads(json.dumps(default))
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(default, dict) and isinstance(data, dict):
                return data
            if isinstance(default, list) and isinstance(data, list):
                return data
            return json.loads(json.dumps(default))
    except Exception:
        return json.loads(json.dumps(default))


def save_json(path: str, data) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_admins() -> list[int]:
    saved = load_json(ADMINS_FILE, [])
    merged = []
    for x in ([OWNER_ID] if OWNER_ID else []) + INITIAL_ADMIN_IDS + saved:
        try:
            uid = int(x)
            if uid > 0 and uid not in merged:
                merged.append(uid)
        except Exception:
            pass
    return merged


admins_list: list[int] = load_admins()
users_db: dict = load_json(USERS_FILE, {})
stats_db: dict = load_json(
    STATS_FILE,
    {
        "videos_downloaded": 0,
        "audio_extracted": 0,
        "audio_renamed": 0,
    },
)


def save_admins() -> None:
    save_json(ADMINS_FILE, admins_list)


def save_users() -> None:
    save_json(USERS_FILE, users_db)


def save_stats() -> None:
    save_json(STATS_FILE, stats_db)


def inc_stat(key: str) -> None:
    stats_db[key] = int(stats_db.get(key, 0)) + 1
    save_stats()


def is_owner(user_id: int | None) -> bool:
    if not user_id:
        return False
    if OWNER_ID:
        return user_id == OWNER_ID
    return bool(admins_list and user_id == admins_list[0])


def is_admin(user_id: int | None) -> bool:
    if not user_id:
        return False
    return is_owner(user_id) or (user_id in admins_list)


def format_user_tag(user: types.User | dict) -> str:
    if isinstance(user, types.User):
        uid = user.id
        uname = f"@{user.username}" if user.username else "без юзернейма"
        name = user.full_name or "Без имени"
    else:
        uid = user.get("id")
        uname = f"@{user['username']}" if user.get("username") else "без юзернейма"
        name = user.get("full_name") or "Без имени"
    return f"{name} ({uname}) [<code>{uid}</code>]"


async def notify_owner_about_admin(actor: types.User, action_text: str) -> None:
    owner_target = OWNER_ID or (admins_list[0] if admins_list else 0)
    if not owner_target or actor.id == owner_target:
        return
    try:
        await bot.send_message(
            chat_id=owner_target,
            text=f"🛡 <b>Действие админа</b> {format_user_tag(actor)}:\n{action_text}",
            parse_mode="HTML",
        )
    except Exception:
        pass


async def notify_admins_new_user(user: types.User) -> None:
    if not notify_new_users:
        return
    text = f"🆕 <b>Новый пользователь в боте:</b>\n{format_user_tag(user)}"
    for aid in list(admins_list):
        if aid == user.id:
            continue
        try:
            await bot.send_message(chat_id=aid, text=text, parse_mode="HTML")
            await asyncio.sleep(0.03)
        except Exception:
            pass


def track_user(user: types.User | None) -> bool:
    """Возвращает True, если пользователь появился в базе впервые."""
    if not user:
        return False
    uid = str(user.id)
    now = int(time.time())
    is_new = uid not in users_db
    existing = users_db.get(uid, {})
    users_db[uid] = {
        "id": user.id,
        "username": user.username or existing.get("username", ""),
        "full_name": user.full_name or existing.get("full_name", ""),
        "first_seen": existing.get("first_seen", now),
        "last_seen": now,
        "downloads": existing.get("downloads", 0),
        "banned": bool(existing.get("banned", False)),
    }
    save_users()
    return is_new


async def register_and_maybe_notify(user: types.User | None) -> None:
    if not user:
        return
    is_new = track_user(user)
    if is_new:
        await notify_admins_new_user(user)


def is_banned(user_id: int | None) -> bool:
    if not user_id:
        return False
    return bool(users_db.get(str(user_id), {}).get("banned", False))


def format_uptime(seconds: float) -> str:
    sec = int(max(0, seconds))
    days, sec = divmod(sec, 86400)
    hours, sec = divmod(sec, 3600)
    minutes, sec = divmod(sec, 60)
    parts = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    if minutes:
        parts.append(f"{minutes}м")
    parts.append(f"{sec}с")
    return " ".join(parts)


def get_tmp_files() -> list[str]:
    result = []
    for fname in os.listdir("."):
        if fname.startswith(("temp_vid_", "temp_aud_")) and os.path.isfile(fname):
            result.append(fname)
    return result


def parse_imported_users(raw_text: str) -> list[dict]:
    found: dict[int, dict] = {}
    now = int(time.time())

    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("всего пользователей"):
            continue

        m = re.match(
            r"^\d+\.\s*(.+?)\s*\((@[^)\s]+|без юзернейма)\)\s*[—–-]\s*(\d+)(?:\s*\[BAN\])?\s*$",
            line,
        )
        if m:
            raw_name, raw_uname, raw_id = m.groups()
            uid = int(raw_id)
            uname = "" if raw_uname == "без юзернейма" else raw_uname.lstrip("@")
            fname = "" if raw_name == "Без имени" else raw_name.strip()
            found[uid] = {
                "id": uid,
                "username": uname,
                "full_name": fname,
                "first_seen": now,
                "last_seen": now,
                "downloads": 0,
                "banned": "[BAN]" in line,
            }
            continue

        id_matches = re.findall(r"(?<!\d)(\d{5,15})(?!\d)", line)
        uname_match = re.search(r"@([A-Za-z0-9_]{3,})", line)
        for raw_id in id_matches:
            uid = int(raw_id)
            if uid not in found:
                found[uid] = {
                    "id": uid,
                    "username": uname_match.group(1) if uname_match else "",
                    "full_name": "",
                    "first_seen": now,
                    "last_seen": now,
                    "downloads": 0,
                    "banned": False,
                }

    return list(found.values())


def get_start_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    share_text = quote(
        "Качай видео и музыку из TikTok, Instagram, VK и YouTube без водяных знаков!"
    )
    share_url = f"https://t.me/share/url?url=https://t.me/{bot_username}&text={share_text}"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 Как скачать", callback_data="how_to")],
            [
                InlineKeyboardButton(text="ℹ️ О боте", callback_data="about_bot"),
                InlineKeyboardButton(text="💬 Поддержка", callback_data="support_open"),
            ],
            [InlineKeyboardButton(text="🔗 Поделиться", url=share_url)],
        ]
    )


def get_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_start")]
        ]
    )


def get_start_text() -> str:
    return (
        "Привет! 👋\n\n"
        "Я скачиваю видео и звук из TikTok, Instagram, VK и YouTube Shorts.\n\n"
        "Отправь ссылку на видео!"
    )


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name.strip())
    return cleaned[:100] or "audio"


def build_ydl_opts(url: str, file_prefix: str, audio_only: bool = False) -> dict:
    opts = {
        "outtmpl": f"{file_prefix}.%(ext)s",
        "quiet": True,
    }

    if not audio_only:
        opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        opts["max_filesize"] = 49 * 1024 * 1024
    else:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]

    if re.search(YOUTUBE_REGEX, url, flags=re.IGNORECASE):
        if YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
            opts["cookiefile"] = YT_COOKIES_FILE

    return opts


async def check_user_guard(event: types.Message | types.CallbackQuery) -> bool:
    user = event.from_user
    if not user:
        return False
    if is_banned(user.id):
        return False
    if maintenance_mode and not is_admin(user.id):
        msg = "🛠 Идут технические работы. Попробуй чуть позже."
        if isinstance(event, types.Message):
            await event.answer(msg)
        else:
            await event.answer(msg, show_alert=True)
        return False
    return True


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    if not await check_user_guard(message):
        return
    await register_and_maybe_notify(message.from_user)
    waiting_rename.pop(message.from_user.id, None)
    waiting_broadcast.pop(message.from_user.id, None)
    waiting_import.discard(message.from_user.id)
    waiting_support.discard(message.from_user.id)
    waiting_reply.pop(message.from_user.id, None)
    me = await bot.get_me()
    await message.answer(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username),
    )


@dp.message(Command("addadmin"))
async def cmd_addadmin(message: types.Message):
    if not is_owner(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.answer("Использование: <code>/addadmin 123456789</code>", parse_mode="HTML")
        return

    new_admin_id = int(parts[1].strip())
    if new_admin_id not in admins_list:
        admins_list.append(new_admin_id)
        save_admins()
    await message.answer(
        f"👑 Админ добавлен: <code>{new_admin_id}</code>\nВсего админов: <b>{len(admins_list)}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("deladmin"))
async def cmd_deladmin(message: types.Message):
    if not is_owner(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.answer("Использование: <code>/deladmin 123456789</code>", parse_mode="HTML")
        return

    target_id = int(parts[1].strip())
    if target_id == OWNER_ID:
        await message.answer("Главного админа снять нельзя.")
        return
    if target_id not in admins_list:
        await message.answer("Такого ID нет в списке админов.")
        return

    admins_list.remove(target_id)
    save_admins()
    await message.answer(f"🗑 Админ <code>{target_id}</code> удалён.", parse_mode="HTML")


@dp.message(Command("admins"))
async def cmd_admins(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    lines = ["👑 <b>Список админов:</b>"]
    for idx, aid in enumerate(admins_list, start=1):
        role = " (главный)" if is_owner(aid) else ""
        lines.append(f"{idx}. <code>{aid}</code>{role}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("notify_new"))
async def cmd_notify_new(message: types.Message):
    global notify_new_users
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    notify_new_users = not notify_new_users
    state = "ВКЛЮЧЕНЫ ✅" if notify_new_users else "ВЫКЛЮЧЕНЫ 🔕"
    await message.answer(f"Уведомления о новых юзерах: <b>{state}</b>", parse_mode="HTML")


@dp.message(Command("msg"))
async def cmd_msg(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].strip().isdigit() or not parts[2].strip():
        await message.answer(
            "Использование: <code>/msg 123456789 Привет, как дела?</code>",
            parse_mode="HTML",
        )
        return

    target_uid = int(parts[1].strip())
    msg_text = parts[2].strip()

    try:
        await bot.send_message(
            chat_id=target_uid,
            text=f"📩 <b>Сообщение от администратора:</b>\n\n{msg_text}",
            parse_mode="HTML",
        )
        await message.answer(f"✅ Отправлено пользователю <code>{target_uid}</code>.", parse_mode="HTML")
        await notify_owner_about_admin(
            message.from_user, f"написал пользователю <code>{target_uid}</code>: {msg_text[:120]}"
        )
    except Exception as e:
        await message.answer(
            f"❌ Не удалось отправить: <code>{str(e)[:200]}</code>", parse_mode="HTML"
        )


@dp.message(Command("top"))
async def cmd_top(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    ranked = sorted(
        users_db.values(),
        key=lambda u: int(u.get("downloads", 0)),
        reverse=True,
    )
    top_users = [u for u in ranked if int(u.get("downloads", 0)) > 0][:10]

    if not top_users:
        await message.answer("🏆 Пока нет пользователей со скачиваниями.")
        return

    lines = ["🏆 <b>Топ-10 по скачиваниям:</b>\n"]
    for idx, u in enumerate(top_users, start=1):
        name = u.get("full_name") or "Без имени"
        uname = f"@{u['username']}" if u.get("username") else "без юзернейма"
        dl = int(u.get("downloads", 0))
        lines.append(f"{idx}. {name} ({uname}) — <b>{dl}</b> шт. (<code>{u['id']}</code>)")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    now = int(time.time())
    active_24h = sum(
        1 for u in users_db.values() if now - int(u.get("last_seen", 0)) <= 86400
    )
    active_7d = sum(
        1 for u in users_db.values() if now - int(u.get("last_seen", 0)) <= 7 * 86400
    )
    banned_cnt = sum(1 for u in users_db.values() if u.get("banned"))

    text = (
        "📊 <b>Статистика бота</b>\n\n"
        f"👥 Всего в базе: <b>{len(users_db)}</b>\n"
        f"🟢 Активных за 24ч: <b>{active_24h}</b>\n"
        f"🗓 Активных за 7д: <b>{active_7d}</b>\n"
        f"🚫 Забанено: <b>{banned_cnt}</b>\n\n"
        f"🎬 Скачано видео: <b>{stats_db.get('videos_downloaded', 0)}</b>\n"
        f"🎵 Извлечено аудио: <b>{stats_db.get('audio_extracted', 0)}</b>\n"
        f"✏️ Переименовано треков: <b>{stats_db.get('audio_renamed', 0)}</b>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("users"))
async def cmd_users(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    if not users_db:
        await message.answer("Пользователей пока нет: 0")
        return

    lines = [f"👥 Всего пользователей: <b>{len(users_db)}</b>\n"]
    for idx, info in enumerate(users_db.values(), start=1):
        uname = f"@{info['username']}" if info.get("username") else "без юзернейма"
        name = info.get("full_name") or "Без имени"
        ban_mark = " [BAN]" if info.get("banned") else ""
        lines.append(f"{idx}. {name} ({uname}) — <code>{info['id']}</code>{ban_mark}")

    text = "\n".join(lines)
    for chunk_start in range(0, len(text), 3900):
        await message.answer(text[chunk_start : chunk_start + 3900], parse_mode="HTML")


@dp.message(Command("export"))
async def cmd_export(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    payload = json.dumps(users_db, ensure_ascii=False, indent=2).encode("utf-8")
    doc = BufferedInputFile(payload, filename="users_backup.json")
    await message.answer_document(
        document=doc,
        caption=f"📦 Бэкап базы пользователей: {len(users_db)} чел.",
    )


@dp.message(Command("importusers"))
async def cmd_importusers(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        await run_import(message, parts[1])
        return

    waiting_broadcast.pop(message.from_user.id, None)
    waiting_import.add(message.from_user.id)
    await message.answer(
        "Кинь сюда скопированный список из /users (или /cancel для отмены)."
    )


async def run_import(admin_msg: types.Message, raw_text: str) -> None:
    parsed = parse_imported_users(raw_text)
    if not parsed:
        await admin_msg.answer("❌ Не нашёл ни одного ID в тексте.")
        return

    added = 0
    for item in parsed:
        uid_str = str(item["id"])
        existing = users_db.get(uid_str)
        if not existing:
            added += 1
            users_db[uid_str] = item
        else:
            if item.get("username") and not existing.get("username"):
                existing["username"] = item["username"]
            if item.get("full_name") and not existing.get("full_name"):
                existing["full_name"] = item["full_name"]

    save_users()
    await admin_msg.answer(
        f"✅ Готово. Распознано ID: <b>{len(parsed)}</b>, "
        f"новых добавлено: <b>{added}</b>, всего в базе: <b>{len(users_db)}</b>",
        parse_mode="HTML",
    )
    await notify_owner_about_admin(
        admin_msg.from_user, f"импортировал юзеров (распознано {len(parsed)}, новых {added})"
    )


@dp.message(Command("clean"))
async def cmd_clean(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    status = await message.answer("🧹 Проверяю базу на мёртвые чаты...")
    removed = 0
    checked = 0

    for uid_str in list(users_db.keys()):
        uid = int(uid_str)
        if is_admin(uid):
            continue
        checked += 1
        try:
            await bot.send_chat_action(chat_id=uid, action="typing")
            await asyncio.sleep(0.05)
        except Exception as e:
            err_low = str(e).lower()
            if (
                "blocked" in err_low
                or "deactivated" in err_low
                or "chat not found" in err_low
                or "forbidden" in err_low
            ):
                users_db.pop(uid_str, None)
                removed += 1

    save_users()
    await status.edit_text(
        f"🧹 Очистка завершена.\nПроверено: <b>{checked}</b>\nУдалено неактивных: <b>{removed}</b>\nОсталось в базе: <b>{len(users_db)}</b>",
        parse_mode="HTML",
    )
    await notify_owner_about_admin(
        message.from_user, f"запустил /clean (удалено неактивных: {removed})"
    )


@dp.message(Command("userinfo"))
async def cmd_userinfo(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(
            "Использование: <code>/userinfo 123456789</code> или <code>/userinfo @username</code>",
            parse_mode="HTML",
        )
        return

    target = parts[1].strip().lstrip("@").lower()
    found_user = None

    if target.isdigit():
        found_user = users_db.get(target)
    else:
        for u in users_db.values():
            if (u.get("username") or "").lower() == target:
                found_user = u
                break

    if not found_user:
        await message.answer("❌ Пользователь не найден в базе.")
        return

    uname = f"@{found_user['username']}" if found_user.get("username") else "нет"
    name = found_user.get("full_name") or "Без имени"
    ban_status = "Да 🚫" if found_user.get("banned") else "Нет ✅"
    dl_cnt = found_user.get("downloads", 0)

    await message.answer(
        f"👤 <b>Карточка пользователя</b>\n\n"
        f"ID: <code>{found_user['id']}</code>\n"
        f"Имя: <b>{name}</b>\n"
        f"Юзернейм: {uname}\n"
        f"Скачиваний: <b>{dl_cnt}</b>\n"
        f"Бан: <b>{ban_status}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("ban"))
async def cmd_ban(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.answer("Использование: <code>/ban 123456789</code>", parse_mode="HTML")
        return

    uid = int(parts[1].strip())
    if is_admin(uid):
        await message.answer("Админа забанить нельзя.")
        return

    uid_str = str(uid)
    now = int(time.time())
    existing = users_db.get(uid_str, {})
    users_db[uid_str] = {
        "id": uid,
        "username": existing.get("username", ""),
        "full_name": existing.get("full_name", ""),
        "first_seen": existing.get("first_seen", now),
        "last_seen": existing.get("last_seen", now),
        "downloads": existing.get("downloads", 0),
        "banned": True,
    }
    save_users()
    await message.answer(f"🚫 Пользователь <code>{uid}</code> забанен.", parse_mode="HTML")
    await notify_owner_about_admin(message.from_user, f"забанил пользователя <code>{uid}</code>")


@dp.message(Command("unban"))
async def cmd_unban(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await message.answer("Использование: <code>/unban 123456789</code>", parse_mode="HTML")
        return

    uid_str = parts[1].strip()
    if uid_str in users_db:
        users_db[uid_str]["banned"] = False
        save_users()
        await message.answer(f"✅ Пользователь <code>{uid_str}</code> разбанен.", parse_mode="HTML")
        await notify_owner_about_admin(
            message.from_user, f"разбанил пользователя <code>{uid_str}</code>"
        )
    else:
        await message.answer("❌ Такого ID нет в базе.")


@dp.message(Command("maintenance"))
async def cmd_maintenance(message: types.Message):
    global maintenance_mode
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    maintenance_mode = not maintenance_mode
    state_text = (
        "ВКЛЮЧЁН 🛠 (бот отвечает юзерам о техработах)"
        if maintenance_mode
        else "ВЫКЛЮЧЕН ✅ (бот работает штатно)"
    )
    await message.answer(f"Режим техработ: <b>{state_text}</b>", parse_mode="HTML")
    await notify_owner_about_admin(
        message.from_user, f"переключил режим техработ -> <b>{state_text}</b>"
    )


@dp.message(Command("status"))
async def cmd_status(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    tmp_files = get_tmp_files()
    tmp_bytes = sum(os.path.getsize(f) for f in tmp_files)
    tmp_mb = tmp_bytes / (1024 * 1024)
    maint_str = "Да 🛠" if maintenance_mode else "Нет ✅"

    await message.answer(
        f"🩺 <b>Статус бота</b>\n\n"
        f"Аптайм: <b>{format_uptime(time.time() - START_TIME)}</b>\n"
        f"Техработы: <b>{maint_str}</b>\n"
        f"Юзеров в базе: <b>{len(users_db)}</b>\n"
        f"Админов: <b>{len(admins_list)}</b>\n"
        f"Временных файлов: <b>{len(tmp_files)}</b> ({tmp_mb:.2f} МБ)",
        parse_mode="HTML",
    )


@dp.message(Command("cleanup_tmp"))
async def cmd_cleanup_tmp(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    tmp_files = get_tmp_files()
    freed_bytes = 0
    deleted_cnt = 0

    for fname in tmp_files:
        try:
            freed_bytes += os.path.getsize(fname)
            os.remove(fname)
            deleted_cnt += 1
        except Exception:
            pass

    audio_files.clear()
    video_links.clear()
    freed_mb = freed_bytes / (1024 * 1024)
    await message.answer(
        f"🗑 Удалено временных файлов: <b>{deleted_cnt}</b>\n"
        f"Освобождено: <b>{freed_mb:.2f} МБ</b>",
        parse_mode="HTML",
    )
    await notify_owner_about_admin(
        message.from_user, f"очистил временные файлы ({deleted_cnt} шт., {freed_mb:.2f} МБ)"
    )


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        await show_broadcast_preview(message, parts[1].strip(), mode="normal")
        return

    waiting_import.discard(message.from_user.id)
    waiting_broadcast[message.from_user.id] = {"mode": "normal"}
    await message.answer(
        "Напиши текст рассылки одним сообщением (или /cancel для отмены)."
    )


@dp.message(Command("broadcast_slow"))
async def cmd_broadcast_slow(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    track_user(message.from_user)

    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        await show_broadcast_preview(message, parts[1].strip(), mode="slow")
        return

    waiting_import.discard(message.from_user.id)
    waiting_broadcast[message.from_user.id] = {"mode": "slow"}
    await message.answer(
        "Напиши текст для плавной рассылки с паузами (или /cancel для отмены)."
    )


async def show_broadcast_preview(
    message: types.Message, text: str, mode: str = "normal"
) -> None:
    draft_id = f"{message.from_user.id}_{message.message_id}"
    pending_broadcasts[draft_id] = {"text": text, "mode": mode}
    mode_label = "плавная (пауза 0.25с)" if mode == "slow" else "обычная"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Отправить всем", callback_data=f"bc_send:{draft_id}"
                ),
                InlineKeyboardButton(
                    text="🧪 Тест мне", callback_data=f"bc_test:{draft_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена", callback_data=f"bc_cancel:{draft_id}"
                )
            ],
        ]
    )

    await message.answer(
        f"👀 <b>Предпросмотр рассылки</b> ({mode_label}):\n\n{text}",
        reply_markup=kb,
    )


@dp.callback_query(F.data.startswith("bc_test:"))
async def cb_bc_test(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    draft_id = callback.data.split(":", 1)[1]
    draft = pending_broadcasts.get(draft_id)
    if not draft:
        await callback.answer("Черновик устарел", show_alert=True)
        return

    await bot.send_message(chat_id=callback.from_user.id, text=draft["text"])
    await callback.answer("Тест отправлен тебе")


@dp.callback_query(F.data.startswith("bc_cancel:"))
async def cb_bc_cancel(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    draft_id = callback.data.split(":", 1)[1]
    pending_broadcasts.pop(draft_id, None)
    await callback.message.edit_text("❌ Рассылка отменена.")
    await callback.answer()


@dp.callback_query(F.data.startswith("bc_send:"))
async def cb_bc_send(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    draft_id = callback.data.split(":", 1)[1]
    draft = pending_broadcasts.pop(draft_id, None)
    if not draft:
        await callback.answer("Черновик устарел", show_alert=True)
        return

    await callback.message.edit_text("⏳ Запускаю рассылку...")
    await callback.answer()

    delay = 0.25 if draft["mode"] == "slow" else 0.05
    sent_ok = 0
    failed = 0

    for uid_str, u_info in list(users_db.items()):
        if u_info.get("banned"):
            continue
        try:
            await bot.send_message(chat_id=int(uid_str), text=draft["text"])
            sent_ok += 1
            await asyncio.sleep(delay)
        except Exception:
            failed += 1

    await callback.message.edit_text(
        f"✅ Рассылка завершена.\n"
        f"Доставлено: <b>{sent_ok}</b>\n"
        f"Ошибок/блок: <b>{failed}</b>",
        parse_mode="HTML",
    )
    await notify_owner_about_admin(
        callback.from_user,
        f"запустил рассылку ({draft['mode']}): доставлено {sent_ok}, ошибок {failed}",
    )


@dp.callback_query(F.data == "support_open")
async def cb_support_open(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    waiting_support.add(callback.from_user.id)
    await callback.message.edit_text(
        "💬 <b>Поддержка / Предложка</b>\n\n"
        "Напиши следующим сообщением свой вопрос, идею или жалобу — я передам админам.\n"
        "Для отмены отправь /cancel.",
        parse_mode="HTML",
        reply_markup=get_back_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("reply_user:"))
async def cb_reply_user(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    target_uid = int(callback.data.split(":", 1)[1])
    waiting_reply[callback.from_user.id] = target_uid
    await callback.answer("Напиши ответ сообщением")
    await callback.message.answer(
        f"✍️ Напиши ответ пользователю <code>{target_uid}</code> одним сообщением (или /cancel):",
        parse_mode="HTML",
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    await register_and_maybe_notify(message.from_user)
    waiting_broadcast.pop(message.from_user.id, None)
    waiting_import.discard(message.from_user.id)
    waiting_rename.pop(message.from_user.id, None)
    waiting_support.discard(message.from_user.id)
    waiting_reply.pop(message.from_user.id, None)
    await message.answer("Отменено.")


@dp.callback_query(F.data == "how_to")
async def cb_how_to(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    text = (
        "📥 <b>Как скачать видео или звук:</b>\n\n"
        "1. Скопируй ссылку на ролик в TikTok, Instagram Reels, VK или YouTube Shorts.\n"
        "2. Отправь её прямо в этот чат.\n"
        "3. Бот сразу пришлёт видео без водяных знаков, а кнопкой под ним можно будет вытащить чистый звук (MP3)."
    )
    await callback.message.edit_text(
        text, parse_mode="HTML", reply_markup=get_back_keyboard()
    )


@dp.callback_query(F.data == "about_bot")
async def cb_about_bot(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    text = (
        "ℹ️ <b>О боте:</b>\n\n"
        "Быстрый загрузчик медиа без рекламы, подписок и ограничений.\n"
        "Поддерживает TikTok, Instagram Reels, VK, YouTube Shorts и SoundCloud."
    )
    await callback.message.edit_text(
        text, parse_mode="HTML", reply_markup=get_back_keyboard()
    )


@dp.callback_query(F.data == "back_start")
async def cb_back_start(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    waiting_support.discard(callback.from_user.id)
    me = await bot.get_me()
    await callback.message.edit_text(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username),
    )


@dp.message(F.text & ~F.text.regexp(URL_REGEX))
async def handle_text(message: types.Message):
    if not await check_user_guard(message):
        return
    await register_and_maybe_notify(message.from_user)
    user_id = message.from_user.id

    if is_admin(user_id) and user_id in waiting_reply:
        target_uid = waiting_reply.pop(user_id)
        reply_text = message.text.strip()
        try:
            await bot.send_message(
                chat_id=target_uid,
                text=f"💬 <b>Ответ администратора:</b>\n\n{reply_text}",
                parse_mode="HTML",
            )
            await message.answer(f"✅ Ответ отправлен юзеру <code>{target_uid}</code>.", parse_mode="HTML")
            await notify_owner_about_admin(
                message.from_user, f"ответил в поддержке юзеру <code>{target_uid}</code>"
            )
        except Exception as e:
            await message.answer(
                f"❌ Ошибка отправки ответа: <code>{str(e)[:200]}</code>", parse_mode="HTML"
            )
        return

    if is_admin(user_id) and user_id in waiting_import:
        waiting_import.discard(user_id)
        await run_import(message, message.text)
        return

    if is_admin(user_id) and user_id in waiting_broadcast:
        bc_cfg = waiting_broadcast.pop(user_id)
        await show_broadcast_preview(message, message.text, mode=bc_cfg.get("mode", "normal"))
        return

    if user_id in waiting_support:
        waiting_support.discard(user_id)
        ticket_text = message.text.strip()
        reply_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="↩️ Ответить", callback_data=f"reply_user:{user_id}"
                    )
                ]
            ]
        )
        delivered_any = False
        for aid in list(admins_list):
            try:
                await bot.send_message(
                    chat_id=aid,
                    text=(
                        f"📨 <b>Обращение в поддержку</b> от {format_user_tag(message.from_user)}:\n\n"
                        f"{ticket_text}"
                    ),
                    parse_mode="HTML",
                    reply_markup=reply_kb,
                )
                delivered_any = True
                await asyncio.sleep(0.03)
            except Exception:
                pass

        if delivered_any:
            await message.answer("✅ Сообщение отправлено админам. Ожидай ответ.")
        else:
            await message.answer("⚠️ Сейчас нет доступных админов для приёма обращений.")
        return

    target_audio_msg_id = waiting_rename.get(user_id)
    if not target_audio_msg_id:
        return

    src_path = audio_files.get(target_audio_msg_id)
    if not src_path or not os.path.exists(src_path):
        waiting_rename.pop(user_id, None)
        await message.answer("❌ Файл устарел, скачай звук заново.")
        return

    new_title = message.text.strip()[:120]
    if not new_title:
        return

    waiting_rename.pop(user_id, None)
    safe_name = sanitize_filename(new_title)
    renamed_path = os.path.join(
        os.path.dirname(src_path) or ".",
        f"{safe_name}_{message.message_id}.mp3",
    )

    try:
        shutil.copyfile(src_path, renamed_path)
        media = FSInputFile(renamed_path, filename=f"{safe_name}.mp3")
        await message.answer_audio(audio=media, title=new_title)
        inc_stat("audio_renamed")
    except Exception as e:
        await message.answer(
            f"❌ Ошибка:\n<code>{str(e)[:200]}</code>", parse_mode="HTML"
        )
    finally:
        if os.path.exists(renamed_path):
            os.remove(renamed_path)


@dp.message(F.text.regexp(URL_REGEX))
async def handle_url(message: types.Message):
    if not await check_user_guard(message):
        return
    await register_and_maybe_notify(message.from_user)
    match = re.search(URL_REGEX, message.text)
    if not match:
        return
    url = match.group(0)

    status_msg = await message.answer("⏳ Качаю видео...")
    file_prefix = f"temp_vid_{message.from_user.id}_{message.message_id}"
    ydl_opts = build_ydl_opts(url, file_prefix, audio_only=False)

    downloaded_file = None
    try:
        loop = asyncio.get_running_loop()

        def download():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                return ydl.prepare_filename(info)

        downloaded_file = await loop.run_in_executor(None, download)

        if not downloaded_file or not os.path.exists(downloaded_file):
            await status_msg.edit_text(
                "❌ Не удалось скачать (файл тяжелее 50 МБ или доступ закрыт)."
            )
            return

        media = FSInputFile(downloaded_file)
        audio_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🎵 Скачать звук (MP3)", callback_data="get_audio"
                    )
                ]
            ]
        )

        sent_video = await message.answer_video(video=media, reply_markup=audio_kb)
        video_links[sent_video.message_id] = url
        inc_stat("videos_downloaded")
        uid_str = str(message.from_user.id)
        if uid_str in users_db:
            users_db[uid_str]["downloads"] = int(users_db[uid_str].get("downloads", 0)) + 1
            save_users()
        await status_msg.delete()

    except Exception as e:
        await status_msg.edit_text(
            f"❌ Ошибка при скачивании:\n<code>{str(e)[:200]}</code>",
            parse_mode="HTML",
        )

    finally:
        if downloaded_file and os.path.exists(downloaded_file):
            os.remove(downloaded_file)


@dp.callback_query(F.data == "get_audio")
async def cb_get_audio(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    msg_id = callback.message.message_id
    url = video_links.get(msg_id)

    if not url:
        await callback.answer(
            "Ссылка устарела, кинь её в чат ещё раз.", show_alert=True
        )
        return

    await callback.answer("Вытаскиваю звук...")
    status_msg = await callback.message.answer("⏳ Качаю аудио...")
    file_prefix = f"temp_aud_{callback.from_user.id}_{msg_id}"
    ydl_opts = build_ydl_opts(url, file_prefix, audio_only=True)

    downloaded_file = None
    try:
        loop = asyncio.get_running_loop()

        def download():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                return os.path.splitext(filename)[0] + ".mp3"

        downloaded_file = await loop.run_in_executor(None, download)

        if not downloaded_file or not os.path.exists(downloaded_file):
            await status_msg.edit_text("❌ Не удалось вытащить звук.")
            return

        rename_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✏️ Переименовать", callback_data="rename_audio"
                    )
                ]
            ]
        )

        media = FSInputFile(downloaded_file)
        sent_audio = await callback.message.answer_audio(
            audio=media, reply_markup=rename_kb
        )
        audio_files[sent_audio.message_id] = downloaded_file
        inc_stat("audio_extracted")
        await status_msg.delete()
        await callback.message.edit_reply_markup(reply_markup=None)
        video_links.pop(msg_id, None)

    except Exception as e:
        if downloaded_file and os.path.exists(downloaded_file):
            os.remove(downloaded_file)
        await status_msg.edit_text(
            f"❌ Ошибка:\n<code>{str(e)[:200]}</code>", parse_mode="HTML"
        )


@dp.callback_query(F.data == "rename_audio")
async def cb_rename_audio(callback: types.CallbackQuery):
    if not await check_user_guard(callback):
        return
    await register_and_maybe_notify(callback.from_user)
    audio_msg_id = callback.message.message_id
    if audio_msg_id not in audio_files or not os.path.exists(audio_files[audio_msg_id]):
        await callback.answer(
            "Файл недоступен, скачай звук заново.", show_alert=True
        )
        return

    waiting_rename[callback.from_user.id] = audio_msg_id
    await callback.answer("Напиши новое название сообщением")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
