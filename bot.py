import asyncio
import io
import ipaddress
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
from collections import OrderedDict
from urllib.parse import urlsplit

import segno
import yt_dlp
from flask import Flask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

# ============================================================
#  الكلام والزراير: عدّل هنا براحتك (اللي بين علامات التنصيص بس)
# ============================================================
WELCOME = (
    "أهلاً بيك 👋\n\n"
    "🎬 ابعتلي لينك فيديو واختار الجودة أو صوت MP3.\n"
    "📚 تقدر تبعت لحد 5 لينكات في رسالة واحدة.\n"
    "🔳 لعمل QR اكتب: /qr وبعدها اللينك أو الكلام."
)
CAPTION = "يرجى الانضمام لقناة نور الاشراق الاسلاميه"
BUTTONS = [
    ("💛 انضم لقناة نور الاشراق", "https://t.me/nouralishraq"),
    ("💙 تحميل التطبيق من المتجر", "https://play.google.com/store/apps/details?id=com.app.NoorAlishraq"),
]

# ============================================================
#  الإعدادات
# ============================================================
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
MAX_LINKS = 5            # أقصى عدد لينكات في الرسالة
MAX_BYTES = 49_000_000   # تليجرام بيرفض اللي فوق 50 ميجا
MAX_AUDIO_SOURCE = 150_000_000
LINK_TIMEOUT = 240       # ثواني لكل لينك
PARALLEL = 2             # عدد التحميلات في نفس الوقت (السيرفر المجاني ضعيف)
QUALITIES = {'h': [1080, 720, 480, 360], 'm': [480, 360], 'l': [360, 240]}

logging.basicConfig(level=logging.WARNING)
log = logging.getLogger("video_bot")

app_flask = Flask(__name__)


@app_flask.route('/')
def home():
    return "Bot is running 24/7!"


class TooBig(Exception):
    pass


class Stopped(Exception):
    pass


class BadLink(Exception):
    pass


# ---------- التحميل ----------
def ffmpeg_path():
    path = shutil.which('ffmpeg')
    if path:
        return path
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def check_public(url):
    """يمنع اللينكات اللي بتوصل لشبكة السيرفر الداخلية."""
    try:
        host = urlsplit(url).hostname
        addresses = {a[4][0] for a in socket.getaddrinfo(host, None)} if host else set()
    except (OSError, ValueError):
        addresses = set()
    if not addresses or not all(ipaddress.ip_address(a.split('%')[0]).is_global for a in addresses):
        raise BadLink


def fetch(url, folder, stop, limit, **extra):
    """ينزّل لينك واحد ويرجّع (المسار, بيانات الفيديو)."""
    def watch(d):
        if stop.is_set():
            raise Stopped
        if max(d.get('downloaded_bytes') or 0, d.get('total_bytes') or 0) > limit:
            raise TooBig

    options = {
        'outtmpl': os.path.join(folder, '%(format_id)s.%(ext)s'),
        'noplaylist': True,
        'playlist_items': '1',
        'quiet': True,
        'no_warnings': True,
        'noprogress': True,
        'socket_timeout': 30,
        'http_chunk_size': 10485760,
        'ffmpeg_location': ffmpeg_path(),
        'progress_hooks': [watch],
        **extra,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
    if info.get('entries') is not None:
        info = next(iter(info['entries']), None) or {}
    done = info.get('requested_downloads')
    if not done:
        raise yt_dlp.utils.DownloadError('no video in this link')
    return done[0]['filepath'], info


def get_video(url, folder, stop, mode):
    """يجرّب الجودة المطلوبة، ولو الحجم كبير ينزل للأقل."""
    for height in QUALITIES[mode]:
        sub = tempfile.mkdtemp(dir=folder)
        try:
            path, info = fetch(url, sub, stop, MAX_BYTES,
                               format='bv*+ba/b', merge_output_format='mp4',
                               format_sort=['vcodec:h264', f'res:{height}', 'ext:mp4:m4a'])
            if os.path.getsize(path) <= MAX_BYTES:
                return path, info
        except TooBig:
            pass
        shutil.rmtree(sub, ignore_errors=True)
    raise TooBig


def get_audio(url, folder, stop):
    path, info = fetch(url, folder, stop, MAX_AUDIO_SOURCE, format='ba/b')
    out = os.path.join(folder, 'audio.mp3')
    run = subprocess.run([ffmpeg_path(), '-y', '-nostdin', '-loglevel', 'error', '-i', path,
                          '-vn', '-b:a', '128k', out], capture_output=True, timeout=180)
    if run.returncode or not os.path.exists(out):
        raise yt_dlp.utils.DownloadError('no audio in this link')
    if os.path.getsize(out) > MAX_BYTES:
        raise TooBig
    return out, info


def explain(error):
    """يحوّل الخطأ لكلام مفهوم للمستخدم."""
    if isinstance(error, TooBig):
        return "حجمه أكبر من 50 ميجا حتى بأقل جودة، وتليجرام بيرفضه. جرّب الصوت بس أو فيديو أقصر."
    if isinstance(error, (asyncio.TimeoutError, subprocess.TimeoutExpired, Stopped)):
        return "أخد وقت طويل جدًا. جرّب جودة أقل أو فيديو أقصر."
    if isinstance(error, BadLink):
        return "اللينك مش مظبوط أو الموقع مش موجود."
    text = str(error).lower()
    for words, answer in (
        (('not a bot', 'http error 429', 'rate-limit', 'rate limit'), "الموقع رافض التحميل من السيرفر دلوقتي. جرّب بعد شوية."),
        (('private', 'login', 'log in', 'sign in', 'cookies'), "الفيديو خاص أو محتاج تسجيل دخول، فما أقدرش أوصله."),
        (('unsupported url',), "الموقع ده مش مدعوم."),
        (('no audio',), "الفيديو ده مفيهوش صوت."),
        (('no video',), "اللينك ده مفيهوش فيديو."),
        (('not available in your', 'geo'), "الفيديو مش متاح في بلد السيرفر."),
        (('unavailable', 'removed', 'deleted', 'http error 404', 'not found', 'does not exist'), "الفيديو اتمسح أو اللينك غلط."),
    ):
        if any(w in text for w in words):
            return answer
    return "حصل خطأ في التحميل. اتأكد إن اللينك شغال وجرّب تاني."


# ---------- البوت ----------
requests_seen = OrderedDict()   # الطلبات المستنية اختيار الجودة
busy_users = set()
slots = asyncio.Semaphore(PARALLEL)


def remember(user_id, urls):
    key = secrets.token_urlsafe(8)
    requests_seen[key] = (user_id, urls)
    while len(requests_seen) > 3000:
        requests_seen.popitem(last=False)
    return key


def video_keyboard(user_id, url):
    rows = [[InlineKeyboardButton("🎵 حمّل الصوت MP3", callback_data=f"a:{remember(user_id, [url])}")]]
    rows += [[InlineKeyboardButton(text, url=link)] for text, link in BUTTONS]
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(WELCOME)


async def make_qr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.partition(' ')[2].strip()
    if not text:
        await update.message.reply_text("اكتب اللينك أو الكلام بعد الأمر، مثلًا:\n/qr https://t.me/nouralishraq")
        return
    if len(text) > 500:
        await update.message.reply_text("الكلام طويل على الـQR. خليه أقل من 500 حرف.")
        return
    image = io.BytesIO()
    segno.make(text, micro=False).save(image, kind='png', scale=12, border=4)
    image.seek(0)
    await update.message.reply_photo(photo=image, caption="🔳 الـQR جاهز")


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    found = re.findall(r'https?://[^\s<>"]+', message.text or message.caption or '')
    urls = list(dict.fromkeys(found))
    if not urls:
        await message.reply_text("ابعت رابط صحيح يا باشا.")
        return
    note = f"هاخد أول {MAX_LINKS} لينكات بس.\n" if len(urls) > MAX_LINKS else ""
    urls = urls[:MAX_LINKS]
    key = remember(message.from_user.id if message.from_user else 0, urls)
    title = "اختار الجودة:" if len(urls) == 1 else f"عندك {len(urls)} لينكات، اختار الجودة للكل:"
    await message.reply_text(note + title, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 أعلى جودة", callback_data=f"h:{key}")],
        [InlineKeyboardButton("📱 متوسطة", callback_data=f"m:{key}"),
         InlineKeyboardButton("💾 خفيفة", callback_data=f"l:{key}")],
        [InlineKeyboardButton("🎵 صوت بس MP3", callback_data=f"a:{key}")],
    ]))


async def deliver(bot, chat_id, user_id, url, mode):
    stop = threading.Event()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        def work():
            check_public(url)
            return get_audio(url, folder, stop) if mode == 'a' else get_video(url, folder, stop, mode)

        try:
            path, info = await asyncio.wait_for(asyncio.to_thread(work), timeout=LINK_TIMEOUT)
        finally:
            stop.set()
        limits = {'read_timeout': 120, 'write_timeout': 120}
        seconds = int(info.get('duration') or 0) or None
        with open(path, 'rb') as f:
            if mode == 'a':
                await bot.send_audio(chat_id, f, title=(info.get('title') or 'صوت')[:60], filename='audio.mp3',
                                     duration=seconds, caption=CAPTION, **limits)
            else:
                await bot.send_video(chat_id, f, caption=CAPTION, reply_markup=video_keyboard(user_id, url),
                                     duration=seconds, width=info.get('width'), height=info.get('height'),
                                     supports_streaming=True, **limits)


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    mode, _, key = query.data.partition(':')
    user_id, chat_id = query.from_user.id, update.effective_chat.id
    owner, urls = requests_seen.get(key, (None, None))
    if not urls:
        await query.answer("الطلب ده قديم، ابعت اللينك تاني.", show_alert=True)
        return
    if owner and owner != user_id:
        await query.answer("الطلب ده مش بتاعك 🙂", show_alert=True)
        return
    if user_id in busy_users:
        await query.answer("استنى لما التحميل اللي شغال يخلص.", show_alert=True)
        return
    busy_users.add(user_id)
    try:
        await query.answer()
        status = await context.bot.send_message(chat_id, "⏳ جاري التحميل...")
        failed = []
        for number, url in enumerate(urls, 1):
            if len(urls) > 1:
                try:
                    await status.edit_text(f"⏳ جاري تحميل {number} من {len(urls)}...")
                except TelegramError:
                    pass
            try:
                async with slots:
                    await deliver(context.bot, chat_id, user_id, url, mode)
            except Exception as error:
                log.warning("فشل التحميل: %s: %s", type(error).__name__, str(error)[:300])
                failed.append((f"{number}) " if len(urls) > 1 else "") + explain(error))
        try:
            if failed:
                await status.edit_text("⚠️ " + "\n".join(failed))
            else:
                await status.delete()
        except TelegramError:
            pass
    finally:
        busy_users.discard(user_id)


async def on_error(update, context):
    log.error("خطأ في البوت", exc_info=context.error)


async def set_menu(app):
    try:
        await app.bot.set_my_commands([("start", "طريقة الاستخدام"), ("qr", "عمل QR للينك أو كلام")])
    except TelegramError:
        log.warning("ما قدرتش أظبط قايمة الأوامر")


def run_web():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("ناقص TELEGRAM_BOT_TOKEN في إعدادات الاستضافة (Environment).")
    # البوت لازم يشتغل في الـ main thread، والصفحة هي اللي في الخلفية
    threading.Thread(target=run_web, daemon=True).start()
    app = (Application.builder().token(TELEGRAM_BOT_TOKEN)
           .concurrent_updates(16).post_init(set_menu).build())
    new = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler(["start", "help"], start, filters=new))
    app.add_handler(CommandHandler("qr", make_qr, filters=new))
    app.add_handler(MessageHandler(new & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_link))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r'^[hmla]:'))
    app.add_error_handler(on_error)
    print("البوت بيشتغل...")
    app.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
