import asyncio
import os
import yt_dlp
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ضع التوكن بتاعك هنا
TELEGRAM_BOT_TOKEN = '8894741327:AAFBE1BQcBP26r0jwC2KzCx3lRKesXDTAhQ'

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أهلاً! ابعتلي رابط الفيديو وهحملهولك.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text
    
    if not url.startswith(('http://', 'https://')):
        await update.message.reply_text("ابعت رابط صحيح يا باشا.")
        return

    await update.message.reply_text("جاري تحميل الفيديو...")

    ydl_opts = {
        'outtmpl': 'video.%(ext)s',
        'format': 'best[ext=mp4]',
    }

    try:
        def download_video(link):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(link, download=True)
                return ydl.prepare_filename(info)

        filepath = await asyncio.to_thread(download_video, url)

        with open(filepath, 'rb') as video_file:
            await update.message.reply_video(video=video_file, caption="تفضل الفيديو!")

        os.remove(filepath)

    except Exception as e:
        await update.message.reply_text(f"حصل خطأ: {e}")

def main():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    print("البوت بيشتغل...")
    app.run_polling()

if __name__ == '__main__':
    main()