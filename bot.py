import asyncio
import logging
import os
import tempfile
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from flask import Flask
from threading import Thread

logging.basicConfig(level=logging.WARNING)
log = logging.getLogger("video_bot")

app_flask = Flask(__name__)

@app_flask.route('/')
def home():
    return "Bot is running 24/7!"

TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()

def get_caption_and_buttons():
    caption = "يرجى الانضمام لقناة نور الاشراق الاسلاميه"
    keyboard = [
        [InlineKeyboardButton("💛 انضم لقناة نور الاشراق", url="https://t.me/nouralishraq")],
        [InlineKeyboardButton("💙 تحميل التطبيق من المتجر", url="https://play.google.com/store/apps/details?id=com.app.NoorAlishraq")]
    ]
    return caption, InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أهلاً! ابعتلي رابط الفيديو وهحملهولك. لو البوت نايم هياخد حوالي دقيقة عشان يفوق.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text
    if not url.startswith(('http://', 'https://')):
        await update.message.reply_text("ابعت رابط صحيح يا باشا.")
        return

    await update.message.reply_text("⏳ جاري تحميل الفيديو...")

    # فولدر مؤقت لكل طلب، عشان فيديوهات المستخدمين ما تتلخبطش ببعض
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        ydl_opts = {
            'outtmpl': os.path.join(folder, 'video.%(ext)s'),
            'format': 'best[ext=mp4][filesize<50M]/best[ext=mp4]/best',
            'noplaylist': True,
            'quiet': True,
            'no_warnings': True,
            'socket_timeout': 30,
            # منع التحميل على شكل أجزاء لتوفير الرام
            'http_chunk_size': 10485760,
        }

        def download_video(link):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(link, download=True)
                return ydl.prepare_filename(info)

        try:
            filepath = await asyncio.wait_for(asyncio.to_thread(download_video, url), timeout=180.0)

            if os.path.getsize(filepath) > 50 * 1024 * 1024:
                await update.message.reply_text("عذراً، حجم الفيديو أكبر من 50 ميجابايت وحدود تيليجرام تمنع إرساله.")
                return

            caption, reply_markup = get_caption_and_buttons()
            with open(filepath, 'rb') as video_file:
                await update.message.reply_video(
                    video=video_file,
                    caption=caption,
                    reply_markup=reply_markup,
                    read_timeout=120,
                    write_timeout=120,
                )
        except asyncio.TimeoutError:
            await update.message.reply_text("استغرق التحميل وقتاً طويلاً جداً. حاول بفيديو أقصر.")
        except Exception:
            log.exception("فشل التحميل")
            await update.message.reply_text("حدث خطأ أثناء التحميل. تأكد من صحة الرابط.")

def run_web():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))

def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("ناقص TELEGRAM_BOT_TOKEN في إعدادات الاستضافة (Environment).")
    # البوت لازم يشتغل في الـ main thread، والصفحة هي اللي في الخلفية
    Thread(target=run_web, daemon=True).start()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    print("البوت بيشتغل...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()
