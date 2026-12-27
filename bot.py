"""بوت تحميل الفيديوهات والأدوات.

texts.py   كل الكلام والزراير والإعدادات (ده اللي بتعدله)
media.py   التحميل وأدوات الفيديو والصور
docs.py    أدوات Word وPDF
phone.py   فحص الأرقام
vault.py   الخزنة والحاسبة
store.py   المستخدمين والإحصائيات
"""
import asyncio
import html
import io
import logging
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.request
from collections import OrderedDict
from urllib.parse import quote

import segno
from flask import Flask
from telegram import (BotCommand, BotCommandScopeChat, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument,
                      InputMediaPhoto,
                      KeyboardButton, LinkPreviewOptions, ReplyKeyboardMarkup, ReplyKeyboardRemove, ReplyParameters, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults,
                          MessageHandler, TypeHandler, filters)

import docs
import media
import phone
import texts as T
import vault
from store import BLOCKED, MUTED, ON, Store, today

TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
# لو الرقم اتكتب غلط، البوت يشتغل عادي ولوحة التحكم بس تتقفل
OWNER = int(''.join(c for c in os.environ.get('OWNER_ID', '') if c.isdecimal()) or T.OWNER_ID)
MAX_LINKS, MAX_PAGES = 5, 30
TOOL_BYTES = 20_000_000       # تليجرام بيسمح للبوت يقرا ملفات لحد 20 ميجا
JOB_TIMEOUT = 840
Context = ContextTypes.DEFAULT_TYPE

logging.basicConfig(level=logging.WARNING)
logging.getLogger('yt_dlp_quiet').setLevel(logging.CRITICAL)
log = logging.getLogger("video_bot")
store = Store(os.environ.get('DATABASE_URL', '').strip())
app_flask = Flask(__name__)

links = OrderedDict()          # الروابط المستنية اختيار الصيغة
busy = set()
slots = asyncio.Semaphore(2)   # عمليتين في نفس الوقت بس، السيرفر المجاني ضعيف
office = asyncio.Lock()          # تحويل ملف واحد في المرة، عشان الرام
tasks = set()


@app_flask.route('/')
def home():
    return "Bot is running 24/7!"


# ---------- مساعدات ----------
GREEN, BLUE, RED = 'success', 'primary', 'danger'


def color(data):
    """لون الزرار حسب وظيفته: أخضر للأساسي، أزرق للأدوات، أحمر للإلغاء."""
    if data.startswith(('d:h:', 'go:dl', 'go:joined', 'p:make', 'f:make', 'f:topdf', 'o:go:', 'a:')):
        return GREEN
    if data.startswith(('go:cancel', 'go:mute', 'd:a:')):
        return RED
    if data in ('go:home', 'o:home', 't:menu', 's:menu', 'f:menu') or data.startswith('o:user'):
        return None
    return BLUE


def button(text, data, style=''):
    style = color(data) if style == '' else style
    return InlineKeyboardButton(text, url=data, style=style) if data.startswith('https://') else \
        InlineKeyboardButton(text, callback_data=data, style=style)


def keyboard(*rows):
    return InlineKeyboardMarkup([[button(*b) for b in row] for row in rows if row])


async def db(method, *args, default=None):
    """قاعدة البيانات لو وقعت، البوت يكمل عادي."""
    try:
        return await asyncio.to_thread(method, *args)
    except Exception as error:
        log.warning("قاعدة البيانات: %s: %s", type(error).__name__, str(error)[:200])
        return default


async def edit(message, text, markup=None):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramError:
        pass


async def remove(message):
    try:
        await message.delete()
    except TelegramError:
        pass


def remember(uid, urls):
    key = secrets.token_urlsafe(8)
    links[key] = (uid, urls)
    while len(links) > 3000:
        links.popitem(last=False)
    return key


class Job:
    def __init__(self):
        self.stop, self.percent, self.stage = threading.Event(), None, 'download'


async def follow(job, status, part):
    """يحدّث نفس الرسالة بنسبة التحميل."""
    last = None
    while True:
        await asyncio.sleep(3)
        if job.stage == 'shrink':
            text = T.SHRINKING.format(part=part)
        elif job.percent is None:
            continue
        else:
            full = job.percent // 10
            text = f"{T.DOWNLOADING.format(part=part)}\n\n{'▰' * full}{'▱' * (10 - full)}  {job.percent}%"
        if text != last:
            last = text
            await edit(status, text)


async def in_thread(job, work, status=None, part=''):
    ticker = asyncio.create_task(follow(job, status, part)) if status else None
    try:
        return await asyncio.wait_for(asyncio.to_thread(work), JOB_TIMEOUT)
    finally:
        job.stop.set()
        if ticker:
            ticker.cancel()


# ---------- الشاشات ----------
async def home_screen(uid, full=True):
    state = await db(store.state, uid, default=ON)
    return T.WELCOME if full else T.HOME, keyboard(
        [(T.B_DOWNLOAD, 'go:dl')], *sections(),
        [(T.B_PHONE, 'go:phone'), (T.B_QR, 'go:qr')], [(T.B_CALC, 'go:calc'), (T.B_GUIDE, 'go:guide')],
        [(T.B_SHARE, share['url'], None), (T.B_CONTACT, 'go:contact', None)],
        [(T.B_NOTIFY_OFF, 'go:notify', RED) if state == MUTED else (T.B_NOTIFY_ON, 'go:notify', None)])


share = {'url': 'https://t.me/'}      # بيتظبط أول ما البوت يعرف يوزره


def sections():
    return ([(T.B_VIDEO, 'go:video'), (T.B_SOUND, 'go:sound')], [(T.B_PHOTO, 'go:photo'), (T.B_FILES, 'go:files')])


def tools_menu():
    return keyboard([(T.B_TRIM, 't:trim'), (T.B_SPLIT, 't:split')],
                    [(T.B_SHRINK, 't:shrink'), (T.B_SPEED, 't:speed')],
                    [(T.B_GIF, 't:gif'), (T.B_FRAME, 't:frame')],
                    [(T.B_MUTE, 't:mute', RED), (T.B_AUDIO, 't:mp3', GREEN)])


def sound_menu():
    return keyboard([(T.B_AUDIO, 's:mp3', GREEN), (T.B_VOICE, 's:voice')], [(T.B_TRIM, 's:trim'), (T.B_FAST, 's:fast')])


def under_video(uid=0, url=None):
    audio = f'a:{remember(uid, [url])}' if url else 'a:-'
    return keyboard([(T.B_AUDIO, audio), (T.B_TOOLS, 'v:tools')], *[[(*b, None)] for b in T.BUTTONS])


# ---------- الحماية: الاشتراك والحد اليومي ----------
members = {}      # آخر مرة اتأكدنا إن المستخدم مشترك
asked = {}        # آخر مرة طلبنا منه يشترك، عشان الألبوم ما يطلّعش الرسالة 10 مرات


async def force_on():
    """شغال من الأول، والمالك يقفله من لوحة التحكم."""
    return await db(store.get, 'force', '1', default='') == '1'


def join_screen():
    return T.JOIN, keyboard([(T.B_JOIN, f"https://t.me/{T.CHANNEL.lstrip('@')}", BLUE)], [(T.B_JOINED, 'go:joined')])


async def gate(update: Update, context: Context):
    """أي رسالة أو ضغطة في الخاص: لازم يكون مشترك في القناة، ولو خرج منها نطلبها تاني."""
    user, chat, query = update.effective_user, update.effective_chat, update.callback_query
    if not user or user.id == OWNER or not chat or chat.type != 'private' or not (update.message or query):
        return
    if query and query.data in ('go:joined', 'go:mute') or not await force_on() or await joined(context.bot, user.id):
        return
    if query:
        await query.answer()
    if time.time() - asked.get(user.id, 0) > 3:
        if len(asked) > 5000:
            asked.clear()
        asked[user.id] = time.time()
        text, markup = join_screen()
        await context.bot.send_message(chat.id, text, reply_markup=markup)
    raise ApplicationHandlerStop


async def joined(bot, uid, fresh=False):
    if not fresh and time.time() - members.get(uid, 0) < 60:
        return True
    try:
        member = await bot.get_chat_member(T.CHANNEL, uid)
    except TelegramError as error:
        log.warning("الاشتراك الإجباري: %s", error)
        return True    # المشكلة من عندنا، ما نوقفش المستخدم
    if member.status in ('member', 'administrator', 'creator') or getattr(member, 'is_member', False):
        if len(members) > 20000:
            members.clear()
        members[uid] = time.time()
        return True
    members.pop(uid, None)
    return False


async def blocked_by(bot, uid):
    """يرجّع (الرسالة, الزراير) لو المستخدم لازم يستنى، وإلا None."""
    await db(store.seen, uid)
    if uid == OWNER:
        return None
    if await force_on() and not await joined(bot, uid):
        return join_screen()
    if await db(store.used_today, uid, default=0) >= T.DAILY_LIMIT:
        return T.LIMIT.format(limit=T.DAILY_LIMIT), None
    return None


# ---------- الأوامر ----------
async def start(update: Update, context: Context):
    context.user_data.clear()
    await lock_vault(context.bot, update.effective_user.id)
    await db(store.seen, update.effective_user.id)
    if OWNER and update.effective_user.id == OWNER:
        await update.message.reply_text(T.OWNER_HELLO, reply_markup=owner_keys())
    if context.args == ['pm'] and OWNER and update.effective_user.id != OWNER:
        try:
            owner = (await context.bot.get_chat(OWNER)).username
        except TelegramError:
            owner = None
        await update.message.reply_text(T.PM_BACK, reply_markup=keyboard(
            [(T.B_PM_BACK, f'https://t.me/{owner}', GREEN)]) if owner else None)
    text, markup = await home_screen(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=markup)


async def show_help(update: Update, context: Context):
    await update.message.reply_text(T.HELP, reply_markup=keyboard([(T.B_DOWNLOAD, 'go:dl')], *sections(), [(T.B_BACK, 'go:home')]))


async def show_id(update: Update, context: Context):
    await update.message.reply_text(f"<code>{update.effective_user.id}</code>")


async def qr_command(update: Update, context: Context):
    text = update.message.text.partition(' ')[2].strip()
    if text:
        await send_qr(update.message, text)
    else:
        context.user_data['wait'] = ('qr',)
        await update.message.reply_text(T.QR_ASK, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))


async def phone_command(update: Update, context: Context):
    text = update.message.text.partition(' ')[2].strip()
    if text:
        await send_phone(update.message, text)
    else:
        context.user_data['wait'] = ('phone',)
        await update.message.reply_text(T.PHONE_ASK, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))


async def send_phone(message, text):
    """بيانات الرقم نفسه بس، والرقم مش بيتحفظ."""
    found = phone.check(text[:40])
    again = InlineKeyboardButton(T.B_AGAIN, callback_data='go:phone')
    if not found:
        await message.reply_text(T.PHONE_BAD, reply_markup=InlineKeyboardMarkup([[again]]))
        return
    rows = [[button(T.B_WHATSAPP, f"https://wa.me/{found['full'][1:]}", GREEN)]] if found['mobile'] else []
    rows.append([InlineKeyboardButton(T.B_COPY, copy_text=CopyTextButton(found['full']), style=BLUE), again])
    await message.reply_text(T.PHONE_CARD.format(**found), reply_markup=InlineKeyboardMarkup(rows))


async def send_qr(message, text):
    if len(text) > 500:
        await message.reply_text(T.QR_LONG)
        return
    image = io.BytesIO()
    segno.make(text, micro=False).save(image, kind='png', scale=12, border=4)
    image.seek(0)
    await message.reply_photo(photo=image, caption=T.QR_READY)


async def pdf_command(update: Update, context: Context):
    status = await update.message.reply_text(T.PDF_START, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
    context.user_data['pdf'] = {'files': [], 'status': status, 'lock': asyncio.Lock()}


# ---------- الرسائل ----------
async def on_text(update: Update, context: Context):
    message, uid = update.message, update.effective_user.id if update.effective_user else 0
    private = message.chat.type == 'private'
    text = message.text or message.caption or ''
    if private and message.text and await owner_key(message, context, uid):
        return
    if private and not message.text and uid in open_vaults:
        await store_file(message, context.bot)
        return
    wait = context.user_data.get('wait') if private else None
    if wait and wait[0] in ('calc', 'pin', 'reset', 'code') and not re.search(r'https?://', text):
        await on_calc(message, context, wait, text)
        return
    if wait and wait[0] == 'send' and uid == OWNER:
        await confirm_send(message, context, wait[1])
        return
    if wait and wait[0] in ('contact', 'reply'):
        await pass_message(message, context, wait)
        return
    if wait and wait[0] == 'who' and uid == OWNER:
        person = await db(store.person, text)
        if not person or person['id'] == OWNER:
            await message.reply_text(T.ONE_MISSING, reply_markup=keyboard([(T.B_FROM_LIST, 'o:users:0')], [(T.B_BACK, 'o:home')]))
        elif person['state'] != ON:
            await message.reply_text(T.ONE_OFF)
        else:
            context.user_data['wait'] = ('send', person['id'])
            await message.reply_text(T.SEND_ASK.format(target=label(person)), reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
        return
    if private and not re.search(r'https?://', text) and (
            wait and wait[0] == 'phone' or not wait and re.fullmatch(r'\+?[\d\s()\-]{8,22}', text.strip())):
        context.user_data.pop('wait', None)
        await send_phone(message, text)
        return
    if wait and wait[0] == 'qr':
        context.user_data.pop('wait')
        await send_qr(message, text)
        return
    if wait and wait[0] == 'trim' and not re.search(r'https?://', text):
        times, limit = media.parse_range(text), 10 if wait[2] == 'cut' else 3
        if not times or times[1] - times[0] > limit * 60:
            await message.reply_text(T.TRIM_LONG.format(limit=limit) if times else T.TRIM_BAD)
            return
        context.user_data.pop('wait')
        status = await message.reply_text(T.WORKING)
        await run_tool(context.bot, message.chat_id, uid, status, wait[1], wait[2], times)
        return
    if wait and wait[0] == 'pages' and not re.search(r'https?://', text):
        pages = docs.parse_pages(text)
        if not pages:
            await message.reply_text(T.PAGES_BAD)
            return
        context.user_data.pop('wait')
        status = await message.reply_text(T.WORKING)
        await run_doc(context.bot, message.chat_id, uid, status, [wait[1]], 'pages', pages)
        return
    urls = list(dict.fromkeys(re.findall(r'https?://[^\s<>"]+', text)))
    if not urls:
        if private:
            await message.reply_text(T.NO_LINK)
        return
    context.user_data.pop('wait', None)
    stop = await blocked_by(context.bot, uid)
    if stop:
        await message.reply_text(stop[0], reply_markup=stop[1])
        return
    note = T.ONLY_FIRST.format(limit=MAX_LINKS) if len(urls) > MAX_LINKS else ''
    urls = urls[:MAX_LINKS]
    title = T.CHOOSE_ONE if len(urls) == 1 else T.CHOOSE_MANY.format(count=len(urls))
    await message.reply_text(title + note, reply_markup=quality_menu(remember(uid, urls)))


def quality_menu(key):
    return keyboard([(T.B_HIGH, f'd:h:{key}')],
                    [(T.B_MEDIUM, f'd:m:{key}'), (T.B_LOW, f'd:l:{key}')],
                    [(T.B_AUDIO, f'd:a:{key}'), (T.B_COVER, f'd:c:{key}', None)])


def video_of(message):
    """الفيديو اللي في الرسالة، سواء فيديو أو GIF أو ملف."""
    if message is None:
        return None
    document = message.document
    if message.video or message.animation or message.video_note:
        return message.video or message.animation or message.video_note
    return document if document and (document.mime_type or '').startswith('video/') else None


def audio_of(message):
    if message is None:
        return None
    document = message.document
    return message.audio or message.voice or (
        document if document and (document.mime_type or '').startswith('audio/') else None)


def photo_of(message):
    if message is None:
        return None
    if message.photo:
        return message.photo[-1]
    document = message.document
    return document if document and (document.mime_type or '').startswith('image/') else None


async def on_media(update: Update, context: Context):
    message = update.message
    if update.effective_user.id in open_vaults:
        await store_file(message, context.bot)
        return
    wait = context.user_data.get('wait')
    if wait and wait[0] == 'send' and update.effective_user.id == OWNER:
        await confirm_send(message, context, wait[1])
        return
    if wait and wait[0] in ('contact', 'reply'):
        await pass_message(message, context, wait)
        return
    reply = {'reply_parameters': ReplyParameters(message.message_id, allow_sending_without_reply=True)}
    if photo_of(message):
        if context.user_data.get('pdf') or message.media_group_id:
            await collect_page(message, context)
        else:
            await message.reply_text(T.PHOTO, **reply, reply_markup=keyboard(
                [(T.B_OCR, 'p:ocr', GREEN), (T.B_READ_QR, 'p:qr')], [(T.B_STICKER, 'p:sticker'), (T.B_TO_PDF, 'p:pdf')]))
    elif video_of(message):
        await message.reply_text(T.TOOLS, reply_markup=tools_menu(), **reply)
    elif audio_of(message):
        await message.reply_text(T.SOUND, reply_markup=sound_menu(), **reply)
    elif not docs.READY:
        await message.reply_text(T.DOC_OFF)
    elif kind_of(message.document) == '.pdf':
        if context.user_data.get('merge'):
            await collect_pdf(message, context)
        else:
            await message.reply_text(T.DOC_PDF, reply_markup=pdf_menu(), **reply)
    elif kind_of(message.document):
        await message.reply_text(T.DOC_OFFICE, reply_markup=keyboard([(T.B_MAKE_PDF, 'f:topdf')]), **reply)
    else:
        await message.reply_text(T.DOC_UNKNOWN)


# ---------- التحميل ----------
async def deliver(bot, chat_id, uid, url, mode, status, part):
    job = Job()
    with media.workspace() as folder:
        def work():
            media.check_public(url)
            if mode == 'c':
                return *media.cover(url, folder), (0, 0, 0)
            path, info = media.get_audio(url, folder, job) if mode == 'a' else media.get_video(url, folder, job, mode)
            return path, info, media.probe(path)

        path, info, (seconds, width, height) = await in_thread(job, work, status, part)
        await edit(status, T.SENDING.format(part=part))
        title = html.escape((info.get('title') or '').strip()[:150])
        facts = [media.clock(seconds)] if seconds else []
        if mode != 'a' and width:
            facts.append(f'{min(width, height)}p')
        facts.append(media.size_text(os.path.getsize(path)))
        caption = '\n'.join(x for x in (f'<b>{title}</b>' if title else '', '  ·  '.join(facts), '', T.CAPTION) if x or x == '').strip()
        if mode == 'c':
            with open(path, 'rb') as f:
                await bot.send_photo(chat_id, f, caption=f'<b>{title}</b>' if title else None, write_timeout=120)
            return
        common = {'caption': caption, 'duration': int(seconds) or None, 'read_timeout': 120, 'write_timeout': 180}
        with open(path, 'rb') as f:
            if mode == 'a':
                await bot.send_audio(chat_id, f, title=(info.get('title') or T.B_AUDIO)[:60], filename='audio.mp3', **common)
            else:
                await bot.send_video(chat_id, f, width=width or None, height=height or None, supports_streaming=True,
                                     reply_markup=under_video(uid, url), **common)


async def on_download(update: Update, context: Context):
    query = update.callback_query
    _, mode, key = query.data.split(':', 2)
    await download(query, context, mode, key, query.message)


async def download(query, context, mode, key, status):
    uid, bot = query.from_user.id, context.bot
    owner, urls = links.get(key, (None, None))
    problem = T.EXPIRED if not urls else T.NOT_YOURS if owner and owner != uid else T.BUSY if uid in busy else None
    if problem:
        await query.answer(problem, show_alert=True)
        return
    busy.add(uid)
    try:
        await query.answer()
        chat_id = query.message.chat.id
        stop = await blocked_by(bot, uid)
        if stop:
            await bot.send_message(chat_id, stop[0], reply_markup=stop[1])
            return
        if status is None:
            status = await bot.send_message(chat_id, T.PREPARING.format(part=''))
        errors = []
        for number, url in enumerate(urls, 1):
            part = T.PART.format(number=number, total=len(urls)) if len(urls) > 1 else ''
            await edit(status, T.PREPARING.format(part=part))
            try:
                async with slots:
                    await deliver(bot, chat_id, uid, url, mode, status, part)
                await db(store.count, uid)
            except Exception as error:
                log.warning("فشل التحميل: %s: %s", type(error).__name__, str(error)[:300])
                errors.append((f'{number}. ' if part else '') + media.explain(error))
        if errors:
            await edit(status, T.FAILED.format(reason='\n'.join(errors)), quality_menu(key))
        else:
            await remove(status)
    finally:
        busy.discard(uid)


# ---------- أدوات الفيديو ----------
async def on_under_video(update: Update, context: Context):
    """الزرارين اللي تحت الفيديو: الصوت والأدوات."""
    query = update.callback_query
    uid, chat_id = query.from_user.id, query.message.chat.id
    video = video_of(query.message)
    if query.data == 'v:tools':
        await query.answer()
        await context.bot.send_message(chat_id, T.TOOLS, reply_markup=tools_menu(), reply_parameters=ReplyParameters(
            query.message.message_id, allow_sending_without_reply=True))
        return
    if video and (video.file_size or 0) <= TOOL_BYTES:
        if uid in busy:
            await query.answer(T.BUSY, show_alert=True)
            return
        await query.answer()
        status = await context.bot.send_message(chat_id, T.WORKING)
        await run_tool(context.bot, chat_id, uid, status, video, 'mp3')
    else:
        await download(query, context, 'a', query.data[2:], None)


async def on_tool(update: Update, context: Context):
    query = update.callback_query
    kind, name, *rest = query.data.split(':')
    original = query.message.reply_to_message
    video = audio_of(original) if kind == 's' else video_of(original)
    if not video:
        await query.answer(T.FILE_GONE, show_alert=True)
        return
    if query.from_user.id in busy:
        await query.answer(T.BUSY, show_alert=True)
        return
    await query.answer()
    if (video.file_size or 0) > TOOL_BYTES:
        await edit(query.message, T.FILE_BIG)
    elif name == 'menu':
        context.user_data.pop('wait', None)
        await edit(query.message, *((T.SOUND, sound_menu()) if kind == 's' else (T.TOOLS, tools_menu())))
    elif name == 'trim':
        context.user_data['wait'] = ('trim', video, 'cut' if kind == 's' else 'trim')
        await edit(query.message, T.TRIM_ASK.format(limit=10 if kind == 's' else 3), keyboard([(T.B_BACK, f'{kind}:menu')]))
    elif name == 'speed' and not rest:
        buttons = [(text, f't:speed:{rate}') for text, rate in T.SPEEDS]
        await edit(query.message, T.SPEED_ASK, keyboard(buttons[:2], buttons[2:], [(T.B_BACK, 't:menu')]))
    elif name == 'split' and not rest:
        await edit(query.message, T.SPLIT_ASK, keyboard(
            [(T.SPLIT_SECONDS.format(seconds=s), f't:split:{s}') for s in (30, 60, 90)], [(T.B_BACK, 't:menu')]))
    else:
        await edit(query.message, T.WORKING)
        await run_tool(context.bot, query.message.chat.id, query.from_user.id, query.message, video, name,
                       float(rest[0]) if rest else None)


async def run_tool(bot, chat_id, uid, status, video, name, value=None):
    if uid in busy:
        await edit(status, T.BUSY)
        return
    busy.add(uid)
    try:
        stop = await blocked_by(bot, uid)
        if stop:
            await edit(status, *stop)
            return
        async with slots:
            with media.workspace() as folder:
                source = os.path.join(folder, 'source')
                await (await bot.get_file(video.file_id)).download_to_drive(source, read_timeout=120)
                job = {
                    'trim': lambda: [media.trim(source, folder, *value)],
                    'split': lambda: media.split(source, folder, int(value)),
                    'shrink': lambda: [media.shrink(source, folder)],
                    'gif': lambda: [media.gif(source, folder)],
                    'mp3': lambda: [media.to_mp3(source, os.path.join(folder, 'audio.mp3'))],
                    'mute': lambda: [media.mute(source, folder)],
                    'frame': lambda: [media.frame(source, folder)],
                    'speed': lambda: [media.speed(source, folder, value)],
                    'voice': lambda: [media.voice(source, folder)],
                    'cut': lambda: [media.cut_audio(source, folder, *value)],
                    'fast': lambda: [media.fast_audio(source, folder)],
                }[name]

                def work():
                    return [(p, media.probe(p)) for p in job()]

                results = await in_thread(Job(), work)
                for number, (path, (seconds, width, height)) in enumerate(results, 1):
                    common = {'duration': int(seconds) or None, 'read_timeout': 120, 'write_timeout': 180}
                    with open(path, 'rb') as f:
                        if name == 'frame':
                            await bot.send_photo(chat_id, f, write_timeout=120)
                        elif name == 'voice':
                            await bot.send_voice(chat_id, f, **common)
                        elif name in ('mp3', 'cut', 'fast'):
                            await bot.send_audio(chat_id, f, title=T.B_AUDIO, filename='audio.mp3',
                                                 caption=T.CAPTION, **common)
                        elif name == 'gif':
                            await bot.send_animation(chat_id, f, width=width, height=height, **common)
                        else:
                            caption = {
                                'trim': f'{media.clock(seconds)}  ·  {media.size_text(os.path.getsize(path))}',
                                'mute': media.size_text(os.path.getsize(path)),
                                'speed': f'⚡ {value}x  ·  {media.clock(seconds)}',
                                'split': T.PART_CAPTION.format(number=number, total=len(results)),
                                'shrink': T.SHRUNK.format(before=media.size_text(os.path.getsize(source)),
                                                          after=media.size_text(os.path.getsize(path))),
                            }[name]
                            await bot.send_video(chat_id, f, caption=caption, width=width, height=height,
                                                 supports_streaming=True, **common,
                                                 reply_markup=None if name == 'split' else under_video())
        await db(store.count, uid)
        await remove(status)
    except media.Problem as error:
        original = status.reply_to_message
        await edit(status, str(error), tools_menu() if video_of(original) else sound_menu() if audio_of(original) else None)
    except Exception as error:
        log.warning("أداة %s: %s: %s", name, type(error).__name__, str(error)[:300])
        slow = isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
        await edit(status, T.E_SLOW if slow else T.TOOL_FAILED)
    finally:
        busy.discard(uid)


async def send_long(bot, chat_id, head, text):
    """النص القصير رسالة، والطويل ملف."""
    if len(text) <= 3000:
        await bot.send_message(chat_id, f'{head}\n\n<blockquote>{html.escape(text)}</blockquote>')
    else:
        await bot.send_document(chat_id, io.BytesIO(text.encode('utf-8-sig')), filename='text.txt', caption=head)


# ---------- كلّمنا ----------
contacts = {}      # آخر رسالة من كل مستخدم، عشان محدش يزعج


async def pass_message(message, context, wait):
    """من المستخدم للمالك، أو رد المالك على المستخدم."""
    context.user_data.pop('wait', None)
    bot, user = context.bot, message.from_user
    if wait[0] == 'reply':
        if user.id != OWNER:
            return
        try:
            await bot.send_message(wait[1], T.REPLY_HEAD)
            await bot.copy_message(wait[1], OWNER, message.message_id, reply_markup=keyboard([(T.B_CONTACT, 'go:contact_new')]))
            await message.reply_text(T.REPLY_DONE)
        except TelegramError:
            await message.reply_text(T.REPLY_FAIL)
        return
    if time.time() - contacts.get(user.id, 0) < 60:
        await message.reply_text(T.CONTACT_WAIT)
        return
    contacts[user.id] = time.time()
    if len(contacts) > 5000:
        contacts.clear()
    try:
        await bot.send_message(OWNER, T.CONTACT_NEW.format(
            name=html.escape(user.full_name), username=f'@{user.username}' if user.username else '', id=user.id))
        await bot.copy_message(OWNER, message.chat_id, message.message_id,
                               reply_markup=keyboard([(T.B_REPLY, f'o:reply:{user.id}', GREEN)]))
        await message.reply_text(T.CONTACT_SENT)
    except TelegramError as error:
        log.warning("كلّمنا: %s", error)
        await message.reply_text(T.CONTACT_OFF)


# ---------- الصور ----------
async def collect_page(message, context):
    pdf = context.user_data.setdefault('pdf', {'files': [], 'status': None, 'lock': asyncio.Lock()})
    photo = photo_of(message)
    if len(pdf['files']) < MAX_PAGES and (photo.file_size or 0) <= TOOL_BYTES:
        pdf['files'].append((message.message_id, photo.file_id))
    async with pdf['lock']:
        count = len(pdf['files'])
        if pdf.get('shown') == count and pdf['status']:
            return
        pdf['shown'] = count
        text = T.PDF_FULL if count >= MAX_PAGES else T.PDF_COUNT.format(count=count)
        markup = keyboard([(T.B_PDF_DONE, 'p:make'), (T.B_CANCEL, 'go:cancel')])
        if pdf['status']:
            await edit(pdf['status'], text, markup)
        else:
            pdf['status'] = await message.reply_text(text, reply_markup=markup)


async def on_photo_tool(update: Update, context: Context):
    query = update.callback_query
    uid, bot, status = query.from_user.id, context.bot, query.message
    name = query.data[2:]
    photo = photo_of(status.reply_to_message)
    if name == 'pdf':
        if not photo:
            await query.answer(T.FILE_GONE, show_alert=True)
            return
        await query.answer()
        context.user_data['pdf'] = {'files': [], 'status': status, 'lock': asyncio.Lock()}
        await collect_page(status.reply_to_message, context)
        return
    pdf = context.user_data.get('pdf')
    if name == 'make' and not (pdf and pdf['files']):
        await query.answer(T.PDF_EMPTY, show_alert=True)
        return
    if name in ('sticker', 'ocr', 'qr') and (not photo or (photo.file_size or 0) > TOOL_BYTES):
        await query.answer(T.FILE_GONE, show_alert=True)
        return
    if uid in busy:
        await query.answer(T.BUSY, show_alert=True)
        return
    busy.add(uid)
    try:
        await query.answer()
        stop = await blocked_by(bot, uid)
        if stop:
            await bot.send_message(status.chat.id, stop[0], reply_markup=stop[1])
            return
        await edit(status, T.WORKING)
        async with slots:
            with media.workspace() as folder:
                source = os.path.join(folder, 'image')
                if name == 'sticker':
                    await (await bot.get_file(photo.file_id)).download_to_drive(source)
                    out = await asyncio.to_thread(media.sticker, source, os.path.join(folder, 's.webp'))
                    with open(out, 'rb') as f:
                        await bot.send_sticker(status.chat.id, f)
                elif name in ('ocr', 'qr'):
                    await (await bot.get_file(photo.file_id)).download_to_drive(source)
                    if name == 'ocr':
                        async with office:
                            text = await asyncio.to_thread(docs.ocr, source)
                        if len(re.findall(r'\w', text)) < 2:
                            raise media.Problem(T.OCR_NONE)
                    else:
                        text = await asyncio.to_thread(media.read_qr, source)
                    await send_long(bot, status.chat.id, T.OCR_HEAD if name == 'ocr' else T.QR_FOUND, text)
                else:
                    context.user_data.pop('pdf', None)
                    out = os.path.join(folder, 'images.pdf')
                    for _, file_id in sorted(pdf['files']):
                        await (await bot.get_file(file_id)).download_to_drive(source)
                        await asyncio.to_thread(media.add_page, source, out)
                    with open(out, 'rb') as f:
                        await bot.send_document(status.chat.id, f, filename='images.pdf', write_timeout=180,
                                                caption=T.PDF_READY.format(count=len(pdf['files'])))
        await db(store.count, uid)
        await remove(status)
    except media.Problem as error:
        await edit(status, str(error))
    except Exception as error:
        log.warning("أداة الصور: %s: %s", type(error).__name__, str(error)[:300])
        await edit(status, T.TOOL_FAILED)
    finally:
        busy.discard(uid)


# ---------- الملفات ----------
def pdf_menu():
    return keyboard([(T.B_WORD, 'f:word'), (T.B_TEXT, 'f:text')], [(T.B_IMAGES, 'f:images'), (T.B_COMPRESS, 'f:compress')],
                    [(T.B_PAGES, 'f:pages'), (T.B_MERGE, 'f:merge')])


def kind_of(document):
    """امتداد الملف لو مدعوم، وإلا نص فاضي."""
    if document is None:
        return ''
    if document.mime_type == 'application/pdf':
        return '.pdf'
    suffix = os.path.splitext(document.file_name or '')[1].lower()
    return suffix if suffix == '.pdf' or suffix in docs.OFFICE else ''


async def collect_pdf(message, context):
    merge = context.user_data['merge']
    if len(merge['files']) < docs.MAX_MERGE and (message.document.file_size or 0) <= TOOL_BYTES:
        merge['files'].append((message.message_id, message.document))
    async with merge['lock']:
        count = len(merge['files'])
        if merge.get('shown') == count:
            return
        merge['shown'] = count
        await edit(merge['status'], T.MERGE_COUNT.format(count=count, limit=docs.MAX_MERGE),
                   keyboard([(T.B_MERGE_DONE, 'f:make'), (T.B_CANCEL, 'go:cancel')]))


async def on_doc(update: Update, context: Context):
    query = update.callback_query
    name, status, original = query.data[2:], query.message, query.message.reply_to_message
    document = original.document if original else None
    merge = context.user_data.get('merge')
    if name == 'make':
        if not merge or len(merge['files']) < 2:
            await query.answer(T.MERGE_FEW, show_alert=True)
            return
    elif not kind_of(document):
        await query.answer(T.FILE_GONE, show_alert=True)
        return
    if query.from_user.id in busy:
        await query.answer(T.BUSY, show_alert=True)
        return
    await query.answer()
    if name != 'make' and (document.file_size or 0) > TOOL_BYTES:
        await edit(status, T.FILE_BIG.split('\n')[0])
    elif name == 'menu':
        context.user_data.pop('wait', None)
        await edit(status, T.DOC_PDF, pdf_menu())
    elif name == 'pages':
        context.user_data['wait'] = ('pages', document)
        await edit(status, T.PAGES_ASK, keyboard([(T.B_BACK, 'f:menu')]))
    elif name == 'merge':
        context.user_data['merge'] = {'files': [], 'status': status, 'lock': asyncio.Lock()}
        await collect_pdf(original, context)
    else:
        files = [document]
        if name == 'make':
            files = [d for _, d in sorted(merge['files'], key=lambda x: x[0])]
            context.user_data.pop('merge', None)
        await edit(status, T.WORKING)
        await run_doc(context.bot, status.chat.id, query.from_user.id, status, files, name)


async def run_doc(bot, chat_id, uid, status, files, name, value=None):
    if uid in busy:
        await edit(status, T.BUSY)
        return
    busy.add(uid)
    try:
        stop = await blocked_by(bot, uid)
        if stop:
            await edit(status, *stop)
            return
        stem = re.sub(r'[^\w\- ]', '', os.path.splitext(files[0].file_name or '')[0]).strip()[:60] or 'file'
        async with office:
            with media.workspace() as folder:
                sources = []
                for number, item in enumerate(files):
                    sources.append(os.path.join(folder, f'source{number}'))
                    await (await bot.get_file(item.file_id)).download_to_drive(sources[-1], read_timeout=120)
                source, note = sources[0], None
                work = {
                    'topdf': lambda: docs.to_pdf(source, folder, kind_of(files[0])),
                    'word': lambda: docs.to_word(source, folder),
                    'text': lambda: docs.text_word(source, folder),
                    'images': lambda: docs.images(source, folder),
                    'compress': lambda: docs.compress(source, folder),
                    'pages': lambda: docs.extract(source, folder, value),
                    'make': lambda: docs.merge(sources, folder),
                }[name]
                result = await in_thread(Job(), work)
                if name == 'images':
                    for start_at in range(0, len(result), 10):
                        group = [InputMediaPhoto(open(p, 'rb').read()) for p in result[start_at:start_at + 10]]
                        if len(group) == 1:
                            await bot.send_photo(chat_id, group[0].media, write_timeout=180)
                        else:
                            await bot.send_media_group(chat_id, group, read_timeout=120, write_timeout=180)
                else:
                    if name == 'compress':
                        note = T.SHRUNK.format(before=media.size_text(os.path.getsize(source)),
                                               after=media.size_text(os.path.getsize(result)))
                    elif name == 'word':
                        note = T.DOC_ARABIC
                    if os.path.getsize(result) > media.MAX_BYTES:
                        raise media.Problem(T.E_BIG)
                    with open(result, 'rb') as f:
                        await bot.send_document(chat_id, f, filename=stem + os.path.splitext(result)[1], caption=note,
                                                read_timeout=120, write_timeout=180)
        await db(store.count, uid)
        await remove(status)
    except media.Problem as error:
        await edit(status, str(error))
    except Exception as error:
        log.warning("أداة الملفات %s: %s: %s", name, type(error).__name__, str(error)[:300])
        slow = isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
        await edit(status, T.E_SLOW if slow else T.DOC_FAILED)
    finally:
        busy.discard(uid)


# ---------- الخزنة ----------
open_vaults = {}     # الخزن المفتوحة دلوقتي: المفتاح في الرام بس، وبيتمسح مع القفل
wrong_pins = {}      # محاولات الرقم السري
VAULT_SECONDS, VAULT_PAGE = 300, 5
vault_saving = asyncio.Lock()


async def on_calc(message, context, wait, text):
    """حاسبة حقيقية. ولو المكتوب هو الرقم السري، تتفتح الخزنة. الرقم الغلط بيتعامل كحساب عادي."""
    uid, bot = message.from_user.id, context.bot
    typed = vault.digits(text).strip().rstrip('=').strip()
    if wait[0] == 'pin':
        await new_pin(message, context, wait, typed)
        return
    lock = await db(store.vault_lock, uid)
    if wait[0] == 'reset':
        await reset_phone(message, context, text)
        return
    if wait[0] == 'code':
        await reset_code(message, context, typed)
        return
    if lock and text.strip() in T.VAULT_WORDS:
        await message.reply_text(T.VAULT_HAVE)
        return
    if lock and text.strip() in T.VAULT_FORGOT_WORDS:
        await start_reset(message, context)
        return
    if text.strip() in T.VAULT_WORDS:
        await remove(message)
        if not (store.permanent or saved['ready']):
            await message.chat.send_message(T.VAULT_OFF)
            return
        context.user_data['wait'] = ('pin', None, None)
        await message.chat.send_message(T.VAULT_NEW, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
        return
    if lock and re.fullmatch(r'\d{6,16}', typed):
        recent = [t for t in wrong_pins.get(uid, []) if time.time() - t < 3600]
        if len(recent) < 10:
            wrong_pins[uid] = recent + [time.time()]     # قبل الفحص، عشان الرسايل المتوازية تتحسب
            key = await asyncio.to_thread(vault.unwrap, typed, lock)
            if key:
                wrong_pins.pop(uid, None)
                context.user_data.pop('wait', None)
                await remove(message)
                await open_vault(bot, uid, key)
                return
    result = vault.calculate(text)
    await message.reply_text(T.CALC_RESULT.format(text=html.escape(text.strip()[:120]), result=result) if result else T.CALC_BAD)


async def new_pin(message, context, wait, typed):
    """رقم سري جديد: لخزنة جديدة، أو تغيير لخزنة مفتوحة."""
    uid, (_, first, key) = message.from_user.id, wait
    await remove(message)
    if not re.fullmatch(r'\d{6,16}', typed):
        await message.chat.send_message(T.VAULT_PIN_BAD)
        return
    if first is None:
        context.user_data['wait'] = ('pin', typed, key)
        await message.chat.send_message(T.VAULT_AGAIN)
        return
    if first != typed:
        context.user_data['wait'] = ('pin', None, key)
        await message.chat.send_message(T.VAULT_DIFFERENT)
        return
    context.user_data.pop('wait', None)
    if key is None and await asyncio.to_thread(store.vault_lock, uid):
        return
    key = key or os.urandom(32)
    await asyncio.to_thread(store.set_vault_lock, uid, await asyncio.to_thread(vault.wrap, typed, key))
    await save_backup(context.bot)
    await message.chat.send_message(T.VAULT_READY)
    await open_vault(context.bot, uid, key)
    if vault.SECRET and not await db(store.rescue, uid, default=True):
        note = await message.chat.send_message(T.RESCUE_ASK, reply_markup=keyboard(
            [(T.B_RESCUE_YES, 'v:rescue', GREEN)], [(T.B_RESCUE_NO, 'v:norescue', None)]))
        open_vaults[uid]['shown'].append(note.message_id)


# ---------- استرجاع الرقم السري ----------
reset_tries, reset_codes = {}, {}


def owner_or_no_keys(uid):
    return owner_keys() if uid == OWNER else ReplyKeyboardRemove()


async def contact_shared(update: Update, context: Context):
    """المستخدم أكد رقمه من زرار تليجرام، فالرقم مضمون إنه بتاعه."""
    message, uid = update.message, update.effective_user.id
    session, contact = open_vaults.get(uid), message.contact
    if context.user_data.get('wait') != ('rescue',) or not session:
        return
    await remove(message)
    if contact.user_id != uid:
        await message.chat.send_message(T.RESCUE_WRONG)
        return
    context.user_data.pop('wait', None)
    number = '+' + ''.join(c for c in contact.phone_number if c.isdigit())
    await asyncio.to_thread(store.set_rescue, uid, vault.keep_spare(uid, session['key']), vault.phone_mark(uid, number))
    await save_backup(context.bot)
    await message.chat.send_message(T.RESCUE_DONE, reply_markup=owner_or_no_keys(uid))
    await edit(session['menu'], *await vault_screen(uid))


async def start_reset(message, context):
    uid = message.from_user.id
    row = await db(store.rescue, uid)
    if not row or not vault.SECRET:
        await message.reply_text(T.RESET_NONE)
    elif row[2]:
        await message.reply_text(T.RESET_PENDING.format(hours=max(1, round((row[2] - time.time()) / 3600))),
                                 reply_markup=keyboard([(T.B_RESET_CANCEL, 'r:cancel', RED)]))
    else:
        context.user_data['wait'] = ('reset',)
        await message.reply_text(T.RESET_PHONE, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))


async def reset_phone(message, context, text):
    uid = message.from_user.id
    row = await db(store.rescue, uid)
    recent = [t for t in reset_tries.get(uid, []) if time.time() - t < 86400]
    if not row or len(recent) >= 5:
        context.user_data.pop('wait', None)
        await message.reply_text(T.RESET_MANY if row else T.RESET_NONE)
        return
    reset_tries[uid] = recent + [time.time()]
    await remove(message)
    found = phone.parse(text[:40])
    number = f'+{found.country_code}{phone.phonenumbers.national_significant_number(found)}' if found else \
        '+' + ''.join(c for c in vault.digits(text) if c.isdigit())
    if not vault.same(vault.phone_mark(uid, number), row[1]):
        await message.chat.send_message(T.RESET_BAD)
        return
    context.user_data.pop('wait', None)
    await asyncio.to_thread(store.set_reset, uid, int(time.time() + T.RESET_HOURS * 3600))
    await save_backup(context.bot)
    await message.chat.send_message(T.RESET_WAIT.format(hours=T.RESET_HOURS), reply_markup=keyboard(
        [(T.B_RESET_CANCEL, 'r:cancel', RED)]))


async def reset_code(message, context, typed):
    uid = message.from_user.id
    code, until, tries = reset_codes.get(uid, ('', 0, 0))
    row = await db(store.rescue, uid)
    await remove(message)
    good = code and time.time() < until and tries < 5 and row and row[2] and vault.same(typed, code)
    if code:
        reset_codes[uid] = (code, until, tries + 1)
    key = vault.use_spare(uid, row[0]) if good else None
    if not key:
        await message.chat.send_message(T.RESET_CODE_BAD)
        return
    reset_codes.pop(uid, None)
    await asyncio.to_thread(store.set_reset, uid, 0)
    context.user_data['wait'] = ('pin', None, key)
    await message.chat.send_message(T.VAULT_PIN_NEW)


async def on_reset(update: Update, context: Context):
    query = update.callback_query
    uid, page = query.from_user.id, query.data[2:]
    row = await db(store.rescue, uid)
    await query.answer()
    if page == 'cancel':
        reset_codes.pop(uid, None)
        await asyncio.to_thread(store.set_reset, uid, 0)
        await save_backup(context.bot)
        await edit(query.message, T.RESET_STOPPED)
    elif page == 'code' and row and 0 < row[2] <= time.time():
        code = f'{secrets.randbelow(10 ** 6):06}'
        reset_codes[uid] = (code, time.time() + 600, 0)
        context.user_data['wait'] = ('code',)
        await edit(query.message, T.RESET_CODE.format(code=code), keyboard([(T.B_RESET_CANCEL, 'r:cancel', RED)]))
    else:
        await edit(query.message, T.CANCELLED)


told = set()


async def tell_due(bot):
    """المهلة خلصت: نبعتله زرار الكود، مرة واحدة."""
    due = set(await db(store.due_resets, int(time.time()), default=[]))
    told.intersection_update(due)
    for uid in due - told:
        told.add(uid)
        try:
            await bot.send_message(uid, T.RESET_READY, reply_markup=keyboard(
                [(T.B_RESET_CODE, 'r:code', GREEN)], [(T.B_RESET_CANCEL, 'r:cancel', RED)]))
        except TelegramError as error:
            log.warning("كود الخزنة: %s", error)


async def vault_screen(uid):
    count = len(await db(store.vault_files, uid, default=[]))
    rescue = await db(store.rescue, uid)
    return T.VAULT.format(count=count), keyboard(
        [(T.B_V_SHOW, 'v:show:0', GREEN)],
        [(T.B_V_RESCUE_ON, 'v:unrescue', None) if rescue else (T.B_V_RESCUE_OFF, 'v:rescue')] if vault.SECRET else [],
        [(T.B_V_PIN, 'v:pin'), (T.B_V_DROP, 'v:drop', None)], [(T.B_V_LOCK, 'v:lock', RED)])


async def open_vault(bot, uid, key):
    await lock_vault(bot, uid)
    text, markup = await vault_screen(uid)
    menu = await bot.send_message(uid, text, reply_markup=markup, protect_content=True)
    open_vaults[uid] = {'key': key, 'menu': menu, 'shown': [], 'time': time.time()}
    if (await db(store.rescue, uid) or (0, 0, 0))[2]:      # افتكر الرقم، فمفيش داعي لطلب التعيين
        await db(store.set_reset, uid, 0)
    task = asyncio.create_task(move_old_files(bot, uid))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def move_old_files(bot, uid):
    """ملفات النسخ القديمة كانت في شات المستخدم، فننقلها لمكان ما يتأثرش لو مسح الشات."""
    if not OWNER:
        return
    moved = []
    try:
        for name, file_id, message_id, place in await asyncio.to_thread(store.vault_files, uid):
            if place or message_id > 0:
                continue
            sent = await bot.send_document(OWNER, file_id, caption=T.VAULT_KEEP, disable_notification=True)
            await asyncio.to_thread(store.move_vault_file, uid, name, sent.document.file_id, sent.message_id, OWNER)
            moved.append(-message_id)
            await asyncio.sleep(0.5)
    except (TelegramError, OSError) as error:
        log.warning("نقل الخزنة: %s", error)
    if moved and await save_backup(bot):
        for message_id in moved:
            try:
                await bot.delete_message(uid, message_id)
            except TelegramError:
                pass


async def lock_vault(bot, uid):
    """ينسى المفتاح ويمسح كل اللي اتعرض من الشات."""
    session = open_vaults.pop(uid, None)
    if not session:
        return
    ids = [session['menu'].message_id] + session['shown']
    for start_at in range(0, len(ids), 100):
        try:
            await bot.delete_messages(uid, ids[start_at:start_at + 100])
        except TelegramError as error:
            log.warning("قفل الخزنة: %s", error)


async def close_idle(bot):
    while True:
        await asyncio.sleep(20)
        try:
            await tell_due(bot)
        except Exception:
            log.exception("كود الخزنة")
        for uid, session in list(open_vaults.items()):
            if time.time() - session['time'] > VAULT_SECONDS:
                await lock_vault(bot, uid)


async def store_file(message, bot):
    """يشفّر الملف ويحفظه في شات المالك كملف مقفول، فلو المستخدم مسح الشات يفضل موجود. وما يمسحوش من الشات غير بعد ما نتأكد إنه اتسجل."""
    uid = message.from_user.id
    session = open_vaults[uid]
    session['time'] = time.time()
    kind = next((k for k in ('photo', 'animation', 'video', 'audio', 'voice', 'video_note', 'document') if getattr(message, k)), None)

    async def say(text):
        note = await bot.send_message(uid, text)
        session['shown'].append(note.message_id)

    if not kind or not OWNER:
        await say(T.VAULT_FAIL)
        return
    item = getattr(message, kind)
    item = item[-1] if kind == 'photo' else item
    if (item.file_size or 0) > TOOL_BYTES:
        await say(T.VAULT_BIG)
        return
    try:
        async with slots:
            if len(await asyncio.to_thread(store.vault_files, uid)) >= T.VAULT_MAX:
                await say(T.VAULT_FULL.format(limit=T.VAULT_MAX))
                return
            data = bytes(await (await bot.get_file(item.file_id)).download_as_bytearray())
            info = {'kind': kind, 'name': getattr(item, 'file_name', None) or '', 'caption': message.caption or ''}
            blob = await asyncio.to_thread(vault.seal, session['key'], info, data)
            name = secrets.token_hex(8)
            sent = await bot.send_document(OWNER, blob, filename=f'calc_{name[:6]}.dat', caption=T.VAULT_KEEP, disable_notification=True,
                                           read_timeout=120, write_timeout=180)
        await asyncio.to_thread(store.add_vault_file, uid, name, sent.document.file_id, sent.message_id, OWNER)
        if not await save_backup(bot):
            raise OSError('backup pending')
    except Exception as error:
        log.warning("الخزنة: %s: %s", type(error).__name__, str(error)[:200])
        await say(T.VAULT_FAIL)
        return
    await remove(message)
    if open_vaults.get(uid) is session:
        await edit(session['menu'], *await vault_screen(uid))


async def show_file(bot, uid, session, name, file_id):
    blob = bytes(await (await bot.get_file(file_id)).download_as_bytearray())
    info, data = await asyncio.to_thread(vault.unseal, session['key'], blob)
    kind, options = info['kind'], {}
    if kind in ('video', 'animation', 'audio', 'document'):
        options['filename'] = info['name'] or {'video': 'video.mp4', 'animation': 'gif.mp4', 'audio': 'audio.mp3'}.get(kind, 'file')
    if kind != 'video_note':
        options['caption'] = html.escape(info['caption'][:900]) or None
    sent = await getattr(bot, f'send_{kind}')(uid, data, write_timeout=180, read_timeout=120, disable_notification=True,
                                              reply_markup=keyboard([(T.B_V_DELETE, f'v:del:{name}', RED)]), **options)
    if open_vaults.get(uid) is session:
        session['shown'].append(sent.message_id)
    else:                      # اتقفلت وإحنا بنبعت
        await remove(sent)


async def on_vault(update: Update, context: Context):
    query = update.callback_query
    uid, bot = query.from_user.id, context.bot
    _, page, *rest = query.data.split(':')
    session = open_vaults.get(uid)
    if not session or time.time() - session['time'] > VAULT_SECONDS:
        await query.answer(T.VAULT_LOCKED, show_alert=True)
        await lock_vault(bot, uid)
        await remove(query.message)
        return
    session['time'] = time.time()
    if page == 'show':
        files, first = await db(store.vault_files, uid, default=[]), int(rest[0])
        if not files[first:]:
            await query.answer(T.VAULT_EMPTY, show_alert=True)
            return
        if uid in busy:
            await query.answer(T.BUSY, show_alert=True)
            return
        await query.answer()
        busy.add(uid)
        try:
            for name, file_id, *_ in files[first:first + VAULT_PAGE]:
                if open_vaults.get(uid) is not session:
                    return
                async with slots:
                    await show_file(bot, uid, session, name, file_id)
            session['time'] = time.time()
            if len(files) > first + VAULT_PAGE and open_vaults.get(uid) is session:
                more = await bot.send_message(uid, f'{first + VAULT_PAGE} / {len(files)}', reply_markup=keyboard(
                    [(T.B_V_MORE, f'v:show:{first + VAULT_PAGE}', BLUE), (T.B_V_LOCK, 'v:lock', RED)]))
                session['shown'].append(more.message_id)
        except Exception as error:
            log.warning("عرض الخزنة: %s: %s", type(error).__name__, str(error)[:200])
            session['shown'].append((await bot.send_message(uid, T.TOOL_FAILED)).message_id)
        finally:
            busy.discard(uid)
        return
    await query.answer()
    if page == 'lock':
        context.user_data.pop('wait', None)
        await lock_vault(bot, uid)
    elif page == 'home':
        await edit(session['menu'], *await vault_screen(uid))
    elif page == 'pin':
        context.user_data['wait'] = ('pin', None, session['key'])
        note = await bot.send_message(uid, T.VAULT_PIN_NEW, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
        session['shown'].append(note.message_id)
    elif page == 'rescue' and vault.SECRET:
        context.user_data['wait'] = ('rescue',)
        note = await bot.send_message(uid, T.RESCUE_SHARE, reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton(T.K_RESCUE_SHARE, request_contact=True, style=GREEN)]], resize_keyboard=True, one_time_keyboard=True))
        session['shown'].append(note.message_id)
    elif page == 'norescue':
        await remove(query.message)
    elif page == 'unrescue':
        await asyncio.to_thread(store.drop_rescue, uid)
        await save_backup(bot)
        session['shown'].append((await bot.send_message(uid, T.RESCUE_REMOVED)).message_id)
        await edit(session['menu'], *await vault_screen(uid))
    elif page == 'drop':
        await edit(session['menu'], T.VAULT_SURE, keyboard([(T.B_V_SURE, 'v:sure', RED)], [(T.B_BACK, 'v:home', None)]))
    elif page in ('del', 'sure'):
        files = await db(store.vault_files, uid, default=[])
        gone = files if page == 'sure' else [f for f in files if f[0] == rest[0]]
        if page == 'sure':
            await asyncio.to_thread(store.drop_vault, uid)
        else:
            await asyncio.to_thread(store.drop_vault_file, uid, rest[0])
        await save_backup(bot)
        old_place = int(await db(store.get, 'storage', default='') or 0)
        for _, _, message_id, place in gone:      # من غير مكان = نسخة قديمة: بالسالب في شات المستخدم، وبالموجب في قناة
            try:
                await bot.delete_message(place or (uid if message_id < 0 else old_place), abs(message_id))
            except TelegramError as error:
                log.warning("مسح من الخزنة: %s", error)
        if page == 'sure':
            await lock_vault(bot, uid)
            await bot.send_message(uid, T.VAULT_DROPPED)
        else:
            await remove(query.message)
            await edit(session['menu'], *await vault_screen(uid))


# ---------- التنقل ----------
async def on_go(update: Update, context: Context):
    query = update.callback_query
    uid, page, message = query.from_user.id, query.data[3:], query.message
    back = keyboard([(T.B_BACK, 'go:home')])
    if page == 'joined':
        if not await joined(context.bot, uid, fresh=True):
            await query.answer(T.JOIN_NOT_YET, show_alert=True)
            return
        await query.answer()
        await edit(message, T.JOIN_THANKS, (await home_screen(uid))[1])
        return
    if page == 'mute':     # زرار تحت رسالة الإشعارات
        await db(store.set_state, uid, MUTED)
        await query.answer(T.NOTIFY_STOPPED, show_alert=True)
        try:
            await message.edit_reply_markup(None)
        except TelegramError:
            pass
        return
    await query.answer()
    context.user_data.pop('wait', None)
    if page == 'notify':
        await db(store.seen, uid)
        state = await db(store.state, uid, default=ON)
        await db(store.set_state, uid, ON if state == MUTED else MUTED)
    if page == 'home':
        await lock_vault(context.bot, uid)
    if page in ('home', 'notify'):
        context.user_data.pop('pdf', None)
        context.user_data.pop('merge', None)
        await edit(message, *await home_screen(uid, full=False))
    elif page == 'guide':
        await edit(message, T.WELCOME, back)
    elif page in ('dl', 'video', 'sound', 'photo', 'files'):
        extra = {'photo': [(T.B_PDF, 'go:pdf')], 'files': [(T.B_PDF, 'go:pdf')]}.get(page, [])
        if page == 'photo':
            extra.append((T.B_QR, 'go:qr'))
        await edit(message, {'dl': T.ABOUT_DOWNLOAD, 'video': T.ABOUT_VIDEO, 'sound': T.ABOUT_SOUND,
                             'photo': T.ABOUT_PHOTO, 'files': T.ABOUT_FILES}[page], keyboard(extra, [(T.B_BACK, 'go:home')]))
    elif page in ('contact', 'contact_new'):
        if not OWNER:
            await edit(message, T.CONTACT_OFF, back)
            return
        context.user_data['wait'] = ('contact',)
        if page == 'contact':
            await edit(message, T.CONTACT_ASK, back)
        else:
            await context.bot.send_message(message.chat.id, T.CONTACT_ASK, reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
    elif page == 'calc':
        context.user_data['wait'] = ('calc',)
        await edit(message, T.CALC, back)
    elif page == 'phone':
        context.user_data['wait'] = ('phone',)
        await edit(message, T.PHONE_ASK, back)
    elif page == 'qr':
        context.user_data['wait'] = ('qr',)
        await edit(message, T.QR_ASK, back)
    elif page == 'pdf':
        context.user_data['pdf'] = {'files': [], 'status': message, 'lock': asyncio.Lock()}
        await edit(message, T.PDF_START, back)
    elif page == 'cancel':
        context.user_data.clear()
        await edit(message, T.CANCELLED)


async def on_old(update: Update, context: Context):
    await update.callback_query.answer(T.EXPIRED, show_alert=True)


# ---------- لوحة المالك ----------
# ---------- الخاص بتاع المالك (Chat Automation) ----------
prompted = {}     # آخر مرة بعتنا لكل شخص رسالة "ادخل البوت الأول"
connections = {}  # رقم التوصيلة: None لو مش بتاعة المالك، وإلا هل مسموح بالمسح


async def personal(update: Update, context: Context):
    """اللي يراسل المالك في الخاص من غير ما يكون في البوت، بيجيله رد يدخل البوت.
    رسالته بتتنقل للمالك هنا الأول، وبعدها بتتمسح من الشات. الرسايل القديمة ما بنلمسهاش."""
    if update.business_connection:
        await connected(update.business_connection, context.bot)
        raise ApplicationHandlerStop
    if update.business_message:
        try:
            await check_personal(update.business_message, context.bot)
        except Exception as error:
            log.warning("الخاص: %s: %s", type(error).__name__, str(error)[:200])
        raise ApplicationHandlerStop
    query = update.callback_query
    if query and query.data == 'pm:check':
        await check_visitor(query, context.bot)
        raise ApplicationHandlerStop
    if update.edited_business_message or update.deleted_business_messages:
        raise ApplicationHandlerStop


def remember_link(link):
    mine = bool(OWNER) and link.user.id == OWNER
    connections[link.id] = bool(link.rights and link.rights.can_delete_all_messages) if mine else None
    return mine


async def in_bot(uid):
    """هل داس Start ولسه ما قفلش البوت؟ لو مش عارفين نعتبره موجود، عشان ما نضايقش حد."""
    person = await db(store.person, uid, default=False)
    return person is False or bool(person) and person['state'] != BLOCKED


def visitor_keys(bot):
    return keyboard([(T.B_PM_JOIN, f'https://t.me/{bot.username}?start=pm', BLUE)], [(T.B_PM_CHECK, 'pm:check', GREEN)])


async def check_visitor(query, bot):
    """زرار التحقق اللي في الخاص."""
    message = query.message
    if query.from_user.id == OWNER or connections.get(message.business_connection_id, True) is None:
        await query.answer()
    elif not await in_bot(query.from_user.id):
        await query.answer(T.PM_NOT_YET, show_alert=True)
    else:
        await query.answer()
        await bot.edit_message_text(T.PM_OK, chat_id=message.chat.id, message_id=message.message_id,
                                    business_connection_id=message.business_connection_id)


async def connected(link, bot):
    rights = link.rights
    if not remember_link(link):
        return
    ready = bool(link.is_enabled and rights and rights.can_reply)
    await db(store.put, 'pm_link', link.id if link.is_enabled else '')
    if ready and not connections[link.id] and await db(store.get, 'pm_delete', '1', default='') == '1':
        await bot.send_message(OWNER, T.PM_LINKED_NO_DELETE)
        return
    text = T.PM_LINKED if ready else T.PM_RIGHTS if link.is_enabled else T.PM_UNLINKED
    await bot.send_message(OWNER, text)


async def check_personal(message, bot):
    link, user = message.business_connection_id, message.from_user
    if link not in connections:
        if remember_link(await bot.get_business_connection(link)):
            await db(store.put, 'pm_link', link)
    if connections[link] is None or not user or user.is_bot or user.id == OWNER or message.sender_business_bot \
            or message.chat.type != 'private':
        return
    # لو مش متأكدين من بيانات المستخدمين، ما نضايقش حد مشترك أصلًا
    if not (store.permanent or saved['ready']) or await db(store.get, 'pm', '1', default='') != '1':
        return
    if await in_bot(user.id):
        return
    # المسح بعد ما نتأكد إن نسخة وصلت للمالك بس، ولو النوع ما بيتنقلش نسيب الرسالة
    if connections[link] and await db(store.get, 'pm_delete', '1', default='') == '1' and await relay(bot, message):
        await bot.delete_business_messages(link, [message.message_id])
    if time.time() - prompted.get(user.id, 0) > 20:
        if len(prompted) > 5000:
            prompted.clear()
        prompted[user.id] = time.time()
        await bot.send_message(message.chat.id, T.PM_JOIN, business_connection_id=link, reply_markup=visitor_keys(bot))


async def relay(bot, message):
    """ينقل الرسالة للمالك جوه البوت. يرجّع True لما توصل فعلًا."""
    user = message.from_user
    head = T.PM_NEW.format(name=html.escape(user.full_name), username=f'@{user.username}' if user.username else '', id=user.id)
    markup = keyboard([(T.B_PM_OPEN, f'https://t.me/{user.username}', BLUE)]) if user.username else None
    body = html.escape((message.text or message.caption or '')[:3500 if message.text else 700])
    text = f'{head}\n\n{body}' if body else head
    if message.text:
        await bot.send_message(OWNER, text, reply_markup=markup)
        return True
    for kind in ('photo', 'animation', 'video', 'voice', 'audio', 'document'):
        item = getattr(message, kind)
        if item:
            file = item[-1] if kind == 'photo' else item
            await getattr(bot, f'send_{kind}')(OWNER, file.file_id, caption=text, reply_markup=markup)
            return True
    for kind in ('sticker', 'video_note'):
        if getattr(message, kind):
            await bot.send_message(OWNER, text, reply_markup=markup)
            await getattr(bot, f'send_{kind}')(OWNER, getattr(message, kind).file_id)
            return True
    return False


PAGE = 8
known = {}      # آخر بيانات اتسجلت لكل مستخدم، عشان ما نكتبش في القاعدة مع كل ضغطة


async def track(update: Update, context: Context):
    user, chat, change = update.effective_user, update.effective_chat, update.my_chat_member
    if change and chat.type == 'private' and change.new_chat_member.status == 'kicked':   # قفل البوت
        known.pop(user.id, None)
        await db(store.set_state, user.id, BLOCKED)
        return
    if not (update.message or update.callback_query):
        return
    if not user or user.is_bot or not chat or chat.type != 'private':
        return
    data = (today(), user.full_name[:80], user.username or '')
    if known.get(user.id) != data and await db(store.seen, user.id, *data[1:], default=False) is not False:
        if len(known) > 20000:
            known.clear()
        known[user.id] = data


def label(person):
    return html.escape(person['name'] or (f"@{person['username']}" if person['username'] else str(person['id'])))


async def can_check(bot):
    """البوت لازم يكون مشرف في القناة عشان يعرف مين مشترك."""
    try:
        await bot.get_chat_member(T.CHANNEL, OWNER)
        return True
    except TelegramError:
        return False


async def admin_screen(bot):
    numbers = await db(store.stats, default=dict.fromkeys(('users', 'new', 'active', 'today', 'total'), 0))
    force = await force_on()
    warning = '' if store.permanent or saved['ready'] else T.ADMIN_NO_DB
    if force and not await can_check(bot):
        warning += T.ADMIN_NOT_IN_CHANNEL.format(channel=T.CHANNEL)
    personal_on = await db(store.get, 'pm', '1', default='') == '1' and await db(store.get, 'pm_link', default='')
    return T.ADMIN.format(warning=warning, **numbers), keyboard(
        [(T.B_USERS.format(count=numbers['users']), 'o:users:0', BLUE)],
        [(T.B_SEND, 'o:send', GREEN), (T.B_REFRESH, 'o:home', BLUE)],
        [(T.B_FORCE_ON, 'o:force', GREEN) if force else (T.B_FORCE_OFF, 'o:force', RED)],
        [(T.B_PM_ON, 'o:pm', GREEN) if personal_on else (T.B_PM_OFF, 'o:pm', RED)],
        [(T.B_DEL_ON, 'o:pmdel', GREEN) if await db(store.get, 'pm_delete', '1', default='') == '1' else
         (T.B_DEL_OFF, 'o:pmdel', RED)] if personal_on else [])


async def users_screen(page):
    count = (await db(store.stats, default={'users': 0}))['users']
    page = max(0, min(page, (count - 1) // PAGE))
    rows = [[((name or (f'@{username}' if username else str(uid)))[:40], f'o:user:{uid}')]
            for uid, name, username in await db(store.people, page * PAGE, PAGE, default=[])]
    turn = [(T.B_PREV, f'o:users:{page - 1}')] if page else []
    if (page + 1) * PAGE < count:
        turn.append((T.B_NEXT, f'o:users:{page + 1}'))
    return T.USERS.format(count=count) if count else T.USERS_NONE, keyboard(*rows, turn, [(T.B_BACK, 'o:home')])


async def user_screen(uid):
    person = await db(store.person, uid)
    if not person:
        return T.ONE_MISSING, keyboard([(T.B_BACK, 'o:users:0')])
    text = T.USER_CARD.format(**{
        **person, 'name': html.escape(person['name'] or T.NO_NAME), 'state': T.USER_STATES[person['state']],
        'username': f"@{html.escape(person['username'])}" if person['username'] else T.NO_USERNAME})
    can = person['state'] == ON and person['id'] != OWNER
    return text, keyboard([(T.B_MESSAGE_USER, f'o:one:{uid}')] if can else [], [(T.B_BACK, 'o:users:0')])


def owner_keys():
    return ReplyKeyboardMarkup(
        [[KeyboardButton(T.K_SEND, style=GREEN), KeyboardButton(T.K_USERS, style=BLUE)], [KeyboardButton(T.K_HOME, style=GREEN), KeyboardButton(T.K_PANEL, style=RED)]], resize_keyboard=True, is_persistent=True)


async def owner_key(message, context, uid):
    """الزراير الثابتة، ومعاها زراير النسخة القديمة اللي لسه ظاهرة عند المستخدمين."""
    text = message.text.strip()
    old = {'إرسال رسالة': T.K_SEND, 'عدد المستخدمين': T.K_USERS, 'لوحة التحكم': T.K_PANEL, '📢 إرسال للجميع': T.K_SEND, '📊 عدد المستخدمين': T.K_USERS, '⬇️ تحميل فيديو (عادي)': 'home',
           '⬇ تحميل فيديو (عادي)': 'home'}
    key = 'home' if text == T.K_HOME else old.get(text, text if text in (T.K_SEND, T.K_USERS, T.K_PANEL) else None)
    if not key:
        return False
    if OWNER and uid == OWNER:
        context.user_data.pop('wait', None)
        if text in old:
            await message.reply_text(T.OWNER_HELLO, reply_markup=owner_keys())
        if key == T.K_SEND:
            screen = send_screen()
        elif key == T.K_USERS:
            screen = await users_screen(0)
        else:
            screen = await (home_screen(uid, full=False) if key == 'home' else admin_screen(context.bot))
        await message.reply_text(screen[0], reply_markup=screen[1])
        return True
    if text not in old:
        return False
    # مش المالك: نشيل الزراير القديمة من عنده
    note = T.OWNER_MISSING.format(id=uid) if not OWNER and key != 'home' else T.WELCOME
    await message.reply_text(note, reply_markup=ReplyKeyboardRemove())
    return True


def send_screen():
    return T.SEND_WHO, keyboard([(T.B_TO_ALL, 'o:all'), (T.B_TO_ONE, 'o:who')], [(T.B_BACK, 'o:home')])


async def admin(update: Update, context: Context):
    if not OWNER:
        await update.message.reply_text(T.OWNER_MISSING.format(id=update.effective_user.id))
    elif update.effective_user.id == OWNER:
        context.user_data.pop('wait', None)
        await update.message.reply_text(T.OWNER_HELLO, reply_markup=owner_keys())
        text, markup = await admin_screen(context.bot)
        await update.message.reply_text(text, reply_markup=markup)


async def receivers():
    return [p for p in await db(store.audience, default=[]) if p != OWNER]


async def confirm_send(message, context, target):
    """target: رقم مستخدم واحد، أو None للكل."""
    context.user_data.pop('wait', None)
    if target is None:
        people = await receivers()
        if not people:
            await message.reply_text(T.SEND_NOBODY)
            return
        name = T.TARGET_ALL.format(count=len(people))
    else:
        person = await db(store.person, target)
        if not person or person['state'] != ON:
            await message.reply_text(T.ONE_OFF)
            return
        name = label(person)
    context.user_data['send'] = (message.message_id, target)
    await message.reply_text(T.SEND_CONFIRM.format(target=name), reply_markup=keyboard(
        [(T.B_SEND_NOW, f'o:go:{message.message_id}'), (T.B_CANCEL, 'go:cancel')]))


async def on_admin(update: Update, context: Context):
    query = update.callback_query
    if not OWNER or query.from_user.id != OWNER:
        await query.answer()
        return
    page, _, value = query.data[2:].partition(':')
    message = query.message
    if page == 'pm':
        if not await db(store.get, 'pm_link', default=''):
            await query.answer()
            await edit(message, T.PM_HOW.format(bot=context.bot.username), keyboard([(T.B_BACK, 'o:home')]))
            return
        await db(store.put, 'pm', '' if await db(store.get, 'pm', '1', default='') == '1' else '1')
    if page == 'pmdel':
        await db(store.put, 'pm_delete', '' if await db(store.get, 'pm_delete', '1', default='') == '1' else '1')
    if page == 'force':
        turn_on = not await force_on()
        await db(store.put, 'force', '1' if turn_on else '')
    await query.answer()
    if page == 'go':
        message_id, target = context.user_data.pop('send', (None, None))   # قبل الإرسال، عشان الدوسة التانية ما تبعتش مرتين
        if str(message_id) != value:
            await edit(message, T.CANCELLED)
            return
        await edit(message, T.SEND_RUNNING)
        task = asyncio.create_task(broadcast(context.bot, message_id, message, target))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return
    context.user_data.pop('wait', None)
    if page == 'send':
        await edit(message, *send_screen())
    elif page == 'all':
        count = len(await receivers())
        if not count:
            await edit(message, T.SEND_NOBODY, keyboard([(T.B_BACK, 'o:home')]))
            return
        context.user_data['wait'] = ('send', None)
        await edit(message, T.SEND_ASK.format(target=T.TARGET_ALL.format(count=count)), keyboard([(T.B_BACK, 'o:send')]))
    elif page == 'reply':
        person = await db(store.person, value) or {'id': int(value), 'name': '', 'username': ''}
        context.user_data['wait'] = ('reply', int(value))
        await context.bot.send_message(OWNER, T.REPLY_ASK.format(name=label(person)), reply_markup=keyboard([(T.B_CANCEL, 'go:cancel')]))
    elif page == 'who':
        context.user_data['wait'] = ('who',)
        await edit(message, T.ONE_ASK, keyboard([(T.B_FROM_LIST, 'o:users:0')], [(T.B_BACK, 'o:send')]))
    elif page == 'one':
        person = await db(store.person, value)
        if not person or person['state'] != ON:
            await edit(message, T.ONE_OFF, keyboard([(T.B_BACK, 'o:users:0')]))
            return
        context.user_data['wait'] = ('send', person['id'])
        await edit(message, T.SEND_ASK.format(target=label(person)), keyboard([(T.B_BACK, f'o:user:{value}')]))
    elif page == 'users':
        await edit(message, *await users_screen(int(value)))
    elif page == 'user':
        await edit(message, *await user_screen(int(value)))
    else:
        await edit(message, *await admin_screen(context.bot))


async def broadcast(bot, message_id, status, target=None):
    sent = gone = failed = 0
    markup = keyboard([(T.B_STOP_NOTIFY, 'go:mute')])
    for uid in await receivers() if target is None else [target]:
        for _ in range(3):
            try:
                await bot.copy_message(uid, OWNER, message_id, reply_markup=markup)
                sent += 1
            except RetryAfter as error:
                wait = error.retry_after
                await asyncio.sleep(getattr(wait, 'total_seconds', lambda: wait)() + 1)
                continue
            except (Forbidden, BadRequest) as error:
                if isinstance(error, Forbidden) or 'chat not found' in str(error).lower():
                    await db(store.set_state, uid, BLOCKED)
                    gone += 1
                else:
                    failed += 1
            except TelegramError:
                failed += 1    # من غير إعادة، عشان الرسالة ما توصلش مرتين
            break
        else:
            failed += 1
        await asyncio.sleep(0.06)
    await edit(status, T.SEND_DONE.format(sent=sent, gone=gone, failed=failed))


# ---------- حفظ البيانات في شات المالك ----------
BACKUP_NAME = 'video_bot_data.db'
saved = {'ready': False, 'message': None}   # ready = اتأكدنا من النسخة القديمة، فمسموح نحفظ فوقها


async def load_backup(bot):
    """يرجّع البيانات من الملف المثبّت في شات المالك."""
    if store.permanent or not OWNER or saved['ready']:
        return
    try:
        pinned = (await bot.get_chat(OWNER)).pinned_message
        document = pinned.document if pinned else None
        if document and document.file_name == BACKUP_NAME and pinned.from_user and pinned.from_user.id == bot.id:
            data = bytes(await (await bot.get_file(document.file_id)).download_as_bytearray())
            if await asyncio.to_thread(store.restore, data):
                saved['message'] = pinned.message_id
                known.clear()
            else:
                log.error("نسخة البيانات تالفة، هنسيبها ونبدأ ملف جديد")
        saved['ready'] = True
    except (TelegramError, OSError) as error:
        log.warning("تحميل البيانات: %s", error)     # نجرّب تاني بعدين، ومش هنحفظ فوق القديم


async def save_backup(bot):
    async with vault_saving:      # نسخة واحدة في المرة
        return await _save_backup(bot)


async def _save_backup(bot):
    """True لو كل البيانات محفوظة فعلًا."""
    if store.permanent or not OWNER:
        return store.permanent
    await load_backup(bot)
    if not saved['ready'] or not store.dirty:
        return saved['ready']
    try:
        data = await asyncio.to_thread(store.snapshot)
        if saved['message']:
            try:
                await bot.edit_message_media(InputMediaDocument(data, filename=BACKUP_NAME, caption=T.BACKUP),
                                             chat_id=OWNER, message_id=saved['message'], write_timeout=60)
                return True
            except BadRequest as error:      # الرسالة اتمسحت أو قديمة، نبعت واحدة جديدة
                log.warning("تحديث البيانات: %s", error)
        message = await bot.send_document(OWNER, data, filename=BACKUP_NAME, caption=T.BACKUP,
                                          disable_notification=True, write_timeout=60)
        await bot.pin_chat_message(OWNER, message.message_id, disable_notification=True)
        saved['message'] = message.message_id
        return True
    except (TelegramError, OSError) as error:
        store.dirty = True
        log.warning("حفظ البيانات: %s", error)
        return False


async def keep_saving(bot):
    while True:
        await asyncio.sleep(90)
        try:
            await save_backup(bot)
        except Exception:
            log.exception("حفظ البيانات")


async def before_stop(app):
    for uid in list(open_vaults):
        await lock_vault(app.bot, uid)
    await save_backup(app.bot)


# ---------- التشغيل ----------
async def on_error(update, context):
    log.error("خطأ في البوت", exc_info=context.error)


async def sweep():
    while True:
        await asyncio.sleep(600)
        await asyncio.to_thread(media.clean, 1800)


def visit():
    request = urllib.request.Request(os.environ['RENDER_EXTERNAL_URL'], headers={'User-Agent': 'video-bot-awake'})
    with urllib.request.urlopen(request, timeout=60) as page:
        page.read(100)


async def stay_awake():
    """السيرفر المجاني بينام بعد 15 دقيقة من غير زيارات، فالبوت بيزور صفحته كل 5 دقايق."""
    while os.environ.get('RENDER_EXTERNAL_URL', '').startswith('https://'):
        await asyncio.sleep(300)
        try:
            await asyncio.to_thread(visit)
        except Exception as error:
            log.warning("زيارة الصفحة: %s", error)


async def set_menu(app):
    share['url'] = (f"https://t.me/share/url?url={quote(f'https://t.me/{app.bot.username}')}&text={quote(T.SHARE_TEXT)}")
    await load_backup(app.bot)
    try:
        await app.bot.do_api_request('setMySettings', api_kwargs={'can_connect_to_business': True})
    except TelegramError as error:
        log.warning("تفعيل التوصيل بالخاص: %s", error)
    for work in (sweep(), keep_saving(app.bot), close_idle(app.bot), stay_awake()):
        tasks.add(asyncio.create_task(work))
    commands = [BotCommand('start', 'القائمة الرئيسية'), BotCommand('pdf', 'صور إلى PDF'),
                BotCommand('phone', 'فحص رقم'), BotCommand('qr', 'عمل QR'), BotCommand('help', 'إزاي تستخدم البوت')]
    try:
        await app.bot.set_my_commands(commands)
        if OWNER:
            await app.bot.set_my_commands(commands + [BotCommand('admin', 'لوحة التحكم')],
                                          scope=BotCommandScopeChat(OWNER))
    except TelegramError as error:
        log.warning("قائمة الأوامر: %s", error)


def build():
    app = (Application.builder().token(TOKEN).concurrent_updates(16).post_init(set_menu).post_stop(before_stop)
           .defaults(Defaults(parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True)))
           .build())
    app.add_handler(TypeHandler(Update, personal), group=-3)
    app.add_handler(TypeHandler(Update, track), group=-2)
    app.add_handler(TypeHandler(Update, gate), group=-1)
    new, private = filters.UpdateType.MESSAGE, filters.ChatType.PRIVATE
    for name, handler in (('start', start), ('help', show_help), ('id', show_id), ('qr', qr_command),
                          ('pdf', pdf_command), ('phone', phone_command), ('admin', admin)):
        app.add_handler(CommandHandler(name, handler, filters=new & private))
    app.add_handler(MessageHandler(new & private & filters.CONTACT, contact_shared))
    files = filters.AUDIO | filters.VOICE | filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.VIDEO_NOTE | filters.Document.ALL
    app.add_handler(MessageHandler(new & private & files & ~filters.CaptionRegex(r'https?://'), on_media))
    app.add_handler(MessageHandler(new & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_text))
    for pattern, handler in ((r'^d:[hmlac]:', on_download), (r'^(a:|v:tools$)', on_under_video), (r'^v:', on_vault), (r'^r:', on_reset), (r'^[ts]:', on_tool),
                             (r'^p:', on_photo_tool), (r'^f:', on_doc), (r'^go:', on_go), (r'^o:', on_admin), (r'', on_old)):
        app.add_handler(CallbackQueryHandler(handler, pattern=pattern))
    app.add_error_handler(on_error)
    return app


def run_web():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))


def main():
    if not TOKEN:
        raise SystemExit("ناقص TELEGRAM_BOT_TOKEN في إعدادات الاستضافة (Environment).")
    threading.Thread(target=run_web, daemon=True).start()
    print("البوت بيشتغل...")
    build().run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
