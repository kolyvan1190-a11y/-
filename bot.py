import asyncio
import json
import os
import re
import shutil
from urllib.parse import quote
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
import yt_dlp

# Вставь свой токен бота в кавычки
BOT_TOKEN = "9260089561:AAHa7zVTRqXN6AQRJ-dN7W67bIbt2BsQZAA"

# Вставь свой числовой Telegram ID (например: 123456789)
ADMIN_ID = 6664994954

USERS_FILE = "users.json"
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "cookies.txt")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

video_links = {}
audio_files = {}
waiting_rename = {}
waiting_broadcast = set()

URL_REGEX = r"https?://[^\s]+"
YOUTUBE_REGEX = r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/[^\s]+"


def load_users() -> dict:
    if not os.path.exists(USERS_FILE):
        return {}
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_users(users_data: dict) -> None:
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users_data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


users_db = load_users()


def track_user(user: types.User | None) -> None:
    if not user:
        return
    uid = str(user.id)
    users_db[uid] = {
        "id": user.id,
        "username": user.username or "",
        "full_name": user.full_name or "",
    }
    save_users(users_db)


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and ADMIN_ID and user_id == ADMIN_ID)


def get_start_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    share_text = quote("Качай видео и музыку из TikTok, Instagram, VK и YouTube без водяных знаков!")
    share_url = f"https://t.me/share/url?url=https://t.me/{bot_username}&text={share_text}"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Как скачать", callback_data="how_to")],
        [InlineKeyboardButton(text="ℹ️ О боте", callback_data="about_bot")],
        [InlineKeyboardButton(text="🔗 Поделиться", url=share_url)],
    ])


def get_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_start")]
    ])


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
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    if re.search(YOUTUBE_REGEX, url, flags=re.IGNORECASE):
        if YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
            opts["cookiefile"] = YT_COOKIES_FILE

    return opts


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    track_user(message.from_user)
    waiting_rename.pop(message.from_user.id, None)
    waiting_broadcast.discard(message.from_user.id)
    me = await bot.get_me()
    await message.answer(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username)
    )


@dp.message(Command("users"))
async def cmd_users(message: types.Message):
    track_user(message.from_user)
    if not is_admin(message.from_user.id):
        return

    if not users_db:
        await message.answer("Пользователей пока нет: 0")
        return

    lines = [f"👥 Всего пользователей: <b>{len(users_db)}</b>\n"]
    for idx, info in enumerate(users_db.values(), start=1):
        uname = f"@{info['username']}" if info.get("username") else "без юзернейма"
        name = info.get("full_name") or "Без имени"
        lines.append(f"{idx}. {name} ({uname}) — <code>{info['id']}</code>")

    text = "\n".join(lines)
    for chunk_start in range(0, len(text), 3900):
        await message.answer(text[chunk_start:chunk_start + 3900], parse_mode="HTML")


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    track_user(message.from_user)
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        await run_broadcast(message, parts[1].strip())
        return

    waiting_broadcast.add(message.from_user.id)
    await message.answer("Напиши текст рассылки одним сообщением (или /cancel для отмены).")


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    track_user(message.from_user)
    waiting_broadcast.discard(message.from_user.id)
    waiting_rename.pop(message.from_user.id, None)
    await message.answer("Отменено.")


async def run_broadcast(admin_msg: types.Message, broadcast_text: str) -> None:
    sent_ok = 0
    failed = 0

    for uid_str in list(users_db.keys()):
        try:
            await bot.send_message(chat_id=int(uid_str), text=broadcast_text)
            sent_ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await admin_msg.answer(
        f"✅ Рассылка завершена.\nДоставлено: <b>{sent_ok}</b>\nОшибок/блок: <b>{failed}</b>",
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "how_to")
async def cb_how_to(callback: types.CallbackQuery):
    track_user(callback.from_user)
    text = (
        "📥 <b>Как скачать видео или звук:</b>\n\n"
        "1. Скопируй ссылку на ролик в TikTok, Instagram Reels, VK или YouTube Shorts.\n"
        "2. Отправь её прямо в этот чат.\n"
        "3. Бот сразу пришлёт видео без водяных знаков, а кнопкой под ним можно будет вытащить чистый звук (MP3)."
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=get_back_keyboard())


@dp.callback_query(F.data == "about_bot")
async def cb_about_bot(callback: types.CallbackQuery):
    track_user(callback.from_user)
    text = (
        "ℹ️ <b>О боте:</b>\n\n"
        "Быстрый загрузчик медиа без рекламы, подписок и ограничений.\n"
        "Поддерживает TikTok, Instagram Reels, VK, YouTube Shorts и SoundCloud."
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=get_back_keyboard())


@dp.callback_query(F.data == "back_start")
async def cb_back_start(callback: types.CallbackQuery):
    track_user(callback.from_user)
    me = await bot.get_me()
    await callback.message.edit_text(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username)
    )


@dp.message(F.text & ~F.text.regexp(URL_REGEX))
async def handle_text(message: types.Message):
    track_user(message.from_user)
    user_id = message.from_user.id

    if is_admin(user_id) and user_id in waiting_broadcast:
        waiting_broadcast.discard(user_id)
        await run_broadcast(message, message.text)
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
        f"{safe_name}_{message.message_id}.mp3"
    )

    try:
        shutil.copyfile(src_path, renamed_path)
        media = FSInputFile(renamed_path, filename=f"{safe_name}.mp3")
        await message.answer_audio(audio=media, title=new_title)
    except Exception as e:
        await message.answer(f"❌ Ошибка:\n<code>{str(e)[:200]}</code>", parse_mode="HTML")
    finally:
        if os.path.exists(renamed_path):
            os.remove(renamed_path)


@dp.message(F.text.regexp(URL_REGEX))
async def handle_url(message: types.Message):
    track_user(message.from_user)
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
            await status_msg.edit_text("❌ Не удалось скачать (файл тяжелее 50 МБ или доступ закрыт).")
            return

        media = FSInputFile(downloaded_file)
        audio_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎵 Скачать звук (MP3)", callback_data="get_audio")]
        ])

        sent_video = await message.answer_video(video=media, reply_markup=audio_kb)
        video_links[sent_video.message_id] = url
        await status_msg.delete()

    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка при скачивании:\n<code>{str(e)[:200]}</code>", parse_mode="HTML")

    finally:
        if downloaded_file and os.path.exists(downloaded_file):
            os.remove(downloaded_file)


@dp.callback_query(F.data == "get_audio")
async def cb_get_audio(callback: types.CallbackQuery):
    track_user(callback.from_user)
    msg_id = callback.message.message_id
    url = video_links.get(msg_id)

    if not url:
        await callback.answer("Ссылка устарела, кинь её в чат ещё раз.", show_alert=True)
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

        rename_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Переименовать", callback_data="rename_audio")]
        ])

        media = FSInputFile(downloaded_file)
        sent_audio = await callback.message.answer_audio(audio=media, reply_markup=rename_kb)
        audio_files[sent_audio.message_id] = downloaded_file
        await status_msg.delete()
        await callback.message.edit_reply_markup(reply_markup=None)
        video_links.pop(msg_id, None)

    except Exception as e:
        if downloaded_file and os.path.exists(downloaded_file):
            os.remove(downloaded_file)
        await status_msg.edit_text(f"❌ Ошибка:\n<code>{str(e)[:200]}</code>", parse_mode="HTML")


@dp.callback_query(F.data == "rename_audio")
async def cb_rename_audio(callback: types.CallbackQuery):
    track_user(callback.from_user)
    audio_msg_id = callback.message.message_id
    if audio_msg_id not in audio_files or not os.path.exists(audio_files[audio_msg_id]):
        await callback.answer("Файл недоступен, скачай звук заново.", show_alert=True)
        return

    waiting_rename[callback.from_user.id] = audio_msg_id
    await callback.answer("Напиши новое название сообщением")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
