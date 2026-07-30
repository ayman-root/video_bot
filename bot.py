import asyncio
import os
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from flask import Flask
from threading import Thread

app_flask = Flask(__name__)

@app_flask.route('/')
def home():
    return "Bot is running 24/7!"

TELEGRAM_BOT_TOKEN = '8894741327:AAFBE1BQcBP26r0jwC2KzCx3lRKesXDTAhQ'

def get_caption_and_buttons():
    caption = "يرجى الانضمام لقناة نور الاشراق الاسلاميه"
    keyboard = [
        [InlineKeyboardButton("💛 انضم لقناة نور الاشراق", url="https://t.me/nouralishraq")],
        [InlineKeyboardButton("💙 تحميل التطبيق من المتجر", url="https://play.google.com/store/apps/details?id=com.app.NoorAlishraq")]
    ]
    return caption, InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أهلاً! ابعتلي رابط الفيديو وهحملهولك.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text
    if not url.startswith(('http://', 'https://')):
        await update.message.reply_text("ابعت رابط صحيح يا باشا.")
        return

    await update.message.reply_text("⏳ جاري تحميل الفيديو...")

    ydl_opts = {
        'outtmpl': 'video.%(ext)s',
        'format': 'best[ext=mp4]/best',
        'extractor_args': {'youtube': {'player_client': ['android']}},
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'socket_timeout': 15,
    }

    try:
        def download_video(link):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(link, download=True)
                return ydl.prepare_filename(info)

        filepath = await asyncio.wait_for(asyncio.to_thread(download_video, url), timeout=120.0)

        file_size = os.path.getsize(filepath) / (1024 * 1024)
        if file_size > 50:
            await update.message.reply_text("عذراً، حجم الفيديو أكبر من 50 ميجابايت وحدود تيليجرام تمنع إرساله.")
            if os.path.exists(filepath):
                os.remove(filepath)
            return

        caption, reply_markup = get_caption_and_buttons()

        with open(filepath, 'rb') as video_file:
            await update.message.reply_video(
                video=video_file, 
                caption=caption,
                reply_markup=reply_markup
            )

        if os.path.exists(filepath):
            os.remove(filepath)

    except asyncio.TimeoutError:
        await update.message.reply_text("استغرق التحميل وقتاً طويلاً جداً. حاول بفيديو أقصر.")
    except Exception as e:
        await update.message.reply_text("حدث خطأ أثناء التحميل. تأكد من صحة الرابط.")

def run_bot():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    print("البوت بيشتغل في الخلفية...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    # تشغيل البوت في مسار خلفي بصمت
    bot_thread = Thread(target=run_bot, daemon=True)
    bot_thread.start()
    
    # تشغيل Flask في المسار الأساسي ليبقى السيرفر أخضر أمام Render
    port = int(os.environ.get('PORT', 5000))
    app_flask.run(host='0.0.0.0', port=port)
