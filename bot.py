import asyncio
import os
import yt_dlp
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from flask import Flask
from threading import Thread

app_flask = Flask(__name__)
@app_flask.route('/')
def home():
    return "Bot is running 24/7!"
def run_flask():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))

TELEGRAM_BOT_TOKEN = '8894741327:AAFBE1BQcBP26r0jwC2KzCx3lRKesXDTAhQ'

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أهلاً! ابعتلي رابط الفيديو من (يوتيوب، تيك توك، فيسبوك، انستجرام، تليجرام، سناب شات) وهحملهولك.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text
    if not url.startswith(('http://', 'https://')):
        await update.message.reply_text("ابعت رابط صحيح يا باشا.")
        return

    await update.message.reply_text("جاري تحميل الفيديو... يرجى الانتظار.")

    # إعدادات التحميل تدعم كل المنصات وتتخطى حظر يوتيوب
    ydl_opts = {
        'outtmpl': 'video.%(ext)s',
        # تحميل جودة 720p كحد أقصى عشان نضمن إن الحجم أقل من 50 ميجا (حد تيليجرام)
        'format': 'best[height<=720][ext=mp4]/best[ext=mp4]/best',
        'extractor_args': {'youtube': {'player_client': ['android']}},
        'noplaylist': True, # تحميل فيديو واحد فقط لو كان اللينك فيه قائمة
    }

    try:
        def download_video(link):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(link, download=True)
                return ydl.prepare_filename(info)

        filepath = await asyncio.to_thread(download_video, url)

        # التحقق من حجم الملف قبل الإرسال (تيليجرام بيرفض أكتر من 50 ميجا للبوتات)
        file_size = os.path.getsize(filepath) / (1024 * 1024) # تحويل الحجم لميجابايت
        if file_size > 50:
            await update.message.reply_text("عذراً، حجم الفيديو أكبر من 50 ميجابايت ولا يمكنني إرساله عبر تيليجرام.")
            os.remove(filepath)
            return

        with open(filepath, 'rb') as video_file:
            await update.message.reply_video(video=video_file, caption="تفضل الفيديو! 🎥")

        os.remove(filepath)
    except Exception as e:
        await update.message.reply_text("حصل خطأ أثناء التحميل. تأكد إن اللينك صحيح وإن الفيديو مش خاص (Private).")

def main():
    Thread(target=run_flask).start()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    print("البوت بيشتغل...")
    app.run_polling()

if __name__ == '__main__':
    main()
