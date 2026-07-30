import asyncio
import os
import yt_dlp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from flask import Flask
from threading import Thread

# --- خادم الويب ليبقي البوت يعمل 24/7 ---
app_flask = Flask(__name__)
@app_flask.route('/')
def home():
    return "Bot is running 24/7!"
def run_flask():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
# -----------------------------------------

TELEGRAM_BOT_TOKEN = '8894741327:AAFBE1BQcBP26r0jwC2KzCx3lRKesXDTAhQ'

# تصميم الأزرار والرسالة اللي هتبعت تحت الفيديو
def get_caption_and_buttons():
    caption = "يرجى الانضمام لقناة نور الاشراق الاسلاميه"
    keyboard = [
        [InlineKeyboardButton("💛 انضم لقناة نور الاشراق", url="https://t.me/nouralishraq")],
        [InlineKeyboardButton("💙 تحميل التطبيق من المتجر", url="https://play.google.com/store/apps/details?id=com.app.NoorAlishraq")]
    ]
    return caption, InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("أهلاً! ابعتلي رابط الفيديو من أي منصة (يوتيوب، تيك توك، فيسبوك، انستجرام، تليجرام) وهحملهولك بأعلى جودة.")

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text
    if not url.startswith(('http://', 'https://')):
        await update.message.reply_text("ابعت رابط صحيح يا باشا.")
        return

    await update.message.reply_text("⏳ جاري تحميل الفيديو بأعلى جودة ممكنة...")

    # إعدادات التحميل لتخطي حظر يوتيوب ودعم كل المنصات بأعلى جودة
    ydl_opts = {
        'outtmpl': 'video.%(ext)s',
        # يحمل أفضل جودة mp4، ولو مفيش mp4 بيحمل أي أفضل جوية متاحة
        'format': 'best[ext=mp4]/best',
        'merge_output_format': 'mp4',
        'extractor_args': {'youtube': {'player_client': ['android', 'web']}},
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True
    }

    try:
        # تحميل الفيديو في مسار خلفي حتى لا يتوقف البوت
        def download_video(link):
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(link, download=True)
                return ydl.prepare_filename(info)

        filepath = await asyncio.to_thread(download_video, url)

        # التحقق من حجم الملف (تيليجرام يرفض أكثر من 50 ميجا للبوتات المجانية)
        file_size = os.path.getsize(filepath) / (1024 * 1024)
        if file_size > 50:
            await update.message.reply_text("عذراً، حجم الفيديو بأعلى جودة أكبر من 50 ميجابايت وحدود تيليجرام تمنع إرساله.")
            os.remove(filepath)
            return

        caption, reply_markup = get_caption_and_buttons()

        # إرسال الفيديو مع الأزرار والرسالة
        with open(filepath, 'rb') as video_file:
            await update.message.reply_video(
                video=video_file, 
                caption=caption,
                reply_markup=reply_markup
            )

        # مسح الفيديو من السيرفر لتوفير المساحة
        os.remove(filepath)

    except Exception as e:
        await update.message.reply_text("حدث خطأ أثناء التحميل. تأكد من صحة الرابط أو أن الفيديو ليس خاصاً.")

def main():
    # تشغيل خادم الويب
    Thread(target=run_flask).start()
    
    # تشغيل البوت
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    print("البوت بيشتغل...")
    app.run_polling()

if __name__ == '__main__':
    main()
