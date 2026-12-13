import asyncio
import os
import re
from urllib.parse import quote
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
import yt_dlp

BOT_TOKEN = os.getenv("9260089561:AAHa7zVTRqXN6AQRJ-dN7W67bIbt2BsQZAA")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

video_links = {}
URL_REGEX = r"https?://[^\s]+"


def get_start_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    share_text = quote("Качай видео и музыку из TikTok, Instagram и YouTube без водяных знаков!")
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
        "Я скачиваю видео и звук из TikTok, Instagram и YouTube Shorts.\n\n"
        "Отправь ссылку на видео!"
    )


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    me = await bot.get_me()
    await message.answer(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username)
    )


@dp.callback_query(F.data == "how_to")
async def cb_how_to(callback: types.CallbackQuery):
    text = (
        "📥 <b>Как скачать видео или звук:</b>\n\n"
        "1. Скопируй ссылку на ролик в TikTok, Instagram Reels, YouTube Shorts или VK.\n"
        "2. Отправь её прямо в этот чат.\n"
        "3. Бот сразу пришлёт видео без водяных знаков, а кнопкой под ним можно будет вытащить чистый звук (MP3)."
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=get_back_keyboard())


@dp.callback_query(F.data == "about_bot")
async def cb_about_bot(callback: types.CallbackQuery):
    text = (
        "ℹ️ <b>О боте:</b>\n\n"
        "Быстрый загрузчик медиа без рекламы, подписок и ограничений.\n"
        "Поддерживает TikTok, YouTube Shorts, Instagram Reels, VK и SoundCloud."
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=get_back_keyboard())


@dp.callback_query(F.data == "back_start")
async def cb_back_start(callback: types.CallbackQuery):
    me = await bot.get_me()
    await callback.message.edit_text(
        get_start_text(),
        reply_markup=get_start_keyboard(me.username)
    )


@dp.message(F.text.regexp(URL_REGEX))
async def handle_url(message: types.Message):
    match = re.search(URL_REGEX, message.text)
    if not match:
        return
    url = match.group(0)

    status_msg = await message.answer("⏳ Качаю видео...")
    file_prefix = f"temp_vid_{message.from_user.id}_{message.message_id}"

    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": f"{file_prefix}.%(ext)s",
        "max_filesize": 49 * 1024 * 1024,
        "quiet": True,
    }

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
    msg_id = callback.message.message_id
    url = video_links.get(msg_id)

    if not url:
        await callback.answer("Ссылка устарела, кинь её в чат ещё раз.", show_alert=True)
        return

    await callback.answer("Вытаскиваю звук...")
    status_msg = await callback.message.answer("⏳ Качаю аудио...")
    file_prefix = f"temp_aud_{callback.from_user.id}_{msg_id}"

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": f"{file_prefix}.%(ext)s",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
        "quiet": True,
    }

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

        media = FSInputFile(downloaded_file)
        await callback.message.answer_audio(audio=media)
        await status_msg.delete()
        await callback.message.edit_reply_markup(reply_markup=None)

    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка:\n<code>{str(e)[:200]}</code>", parse_mode="HTML")

    finally:
        if downloaded_file and os.path.exists(downloaded_file):
            os.remove(downloaded_file)
        video_links.pop(msg_id, None)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
