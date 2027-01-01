"""بوت تحميل الفيديوهات والأدوات.

texts.py   كل الكلام والزراير والإعدادات (ده اللي بتعدله)
media.py   التحميل وأدوات الفيديو والصور
docs.py    أدوات Word وPDF
phone.py   فحص الأرقام
vault.py   الخزنة والحاسبة
store.py   المستخدمين والإحصائيات
"""
import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from datetime import date, datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import segno
from flask import Flask, Response, request
from telegram import (BotCommand, BotCommandScopeChat, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument,
                      InputMediaPhoto,
                      KeyboardButton, LabeledPrice, LinkPreviewOptions, ReplyKeyboardMarkup, ReplyKeyboardRemove, ReplyParameters, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults,
                          MessageHandler, TypeHandler, filters)

import box
import docs
import media
import phone
import sticker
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


SHARE_PAGE = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%(title)s</title><style>body{margin:0;min-height:100vh;display:grid;place-content:center;gap:16px;padding:24px;box-sizing:border-box;
background:#0b4f56;color:#fff;font:18px/1.6 -apple-system,system-ui,sans-serif;text-align:center}h1{margin:0;font-size:30px}p{margin:0;opacity:.85}
button{border:0;border-radius:18px;padding:18px 28px;font:700 20px -apple-system,system-ui,sans-serif;color:#20160a;background:#ffb52e}
button+button{background:#ffffff26;color:#fff}code{direction:ltr;word-break:break-all;opacity:.9}</style>
<h1>%(title)s</h1><p>%(note)s</p><button id="s">%(any)s</button><button id="c">%(copy)s</button><code>%(link)s</code><p id="m" role="status"></p>
<script>const d=%(data)s,m=document.getElementById('m');
async function copy(){try{await navigator.clipboard.writeText(d.url)}catch(e){const t=document.createElement('textarea');t.value=d.url;
document.body.append(t);t.select();document.execCommand('copy');t.remove()}m.textContent=d.copied}
document.getElementById('c').onclick=copy;
document.getElementById('s').onclick=async()=>{if(!navigator.share)return copy();
try{await navigator.share({text:d.text,url:d.url})}catch(e){if(e.name!=='AbortError')copy()}}</script></html>"""


@app_flask.route('/share')
def share_page():
    """بتفتح قايمة المشاركة بتاعة الموبايل. اللينك دايمًا للبوت ده بس."""
    if not share['bot']:
        return "Bot is starting, try again in a minute.", 503
    ref = request.args.get('r', '')
    link = bot_link(ref if re.fullmatch(r'[0-9]{1,16}', ref) else '')
    data = json.dumps({'text': T.SHARE_TEXT, 'url': link, 'copied': T.SHARE_PAGE_COPIED}).replace('<', '\\u003c')
    return SHARE_PAGE % {'title': T.SHARE_PAGE_TITLE, 'note': T.SHARE_PAGE_NOTE, 'any': T.SHARE_PAGE_BUTTON, 'copy': T.B_SHARE_COPY,
                         'link': link, 'data': data}


def bot_link(ref=''):
    return f"https://t.me/{share['bot']}" + (f'?start=ref_{ref}' if ref else '')


# ---------- مساعدات ----------
GREEN, BLUE, RED = 'success', 'primary', 'danger'


def color(data):
    """لون الزرار حسب وظيفته: أخضر للأساسي، أزرق للأدوات، أحمر للإلغاء."""
    if data.startswith(('d:h:', 'go:dl', 'go:joined', 'p:make', 'f:make', 'f:topdf', 'o:go:', 'a:')):
        return GREEN
    if data.startswith(('go:cancel', 'go:mute', 'd:a:')):
        return RED
    if data in ('go:home', 'o:home', 't:menu', 's:menu', 'f:menu', 'v:home', 'v:back') or data.startswith('o:user'):
        return None
    return BLUE


def button(text, data, style=''):
    style = color(data) if style == '' else style
    return InlineKeyboardButton(text, url=data, style=style) if data.startswith(('https://', 'tg://')) else \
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
    """يغيّر نفس الرسالة. لو تحت فيديو، الكلام بيتكتب تحت وصفه والأصل بيرجع بعدين."""
    try:
        if message.text is None and has_file(message):
            base = original_caption(message)
            await message.edit_caption(f'{base}{MARK}\n\n{text}'[:1000] if len(base) > 700 else f'{base}{MARK}\n\n{text}',
                                       reply_markup=markup)
        else:
            await message.edit_text(text, reply_markup=markup)
    except BadRequest as error:
        return 'not modified' in str(error).lower()
    except TelegramError:
        return False
    return True


MARK = '\u2063'      # علامة مش بتبان، بتفصل وصف الفيديو الأصلي عن كلام الأدوات


def has_file(message):
    return bool(message.video or message.animation or message.audio or message.photo or message.document or message.voice)


def original_caption(message):
    return (message.caption_html or '').split(MARK)[0].rstrip()


async def finish(status, markup=None):
    """بعد ما النتيجة توصل: رسالة الخطوات تختفي، والفيديو يرجع لشكله."""
    if not has_file(status):
        await remove(status)
        return
    try:
        await status.edit_caption(original_caption(status) or None, reply_markup=markup or under_video())
    except TelegramError:
        pass


panels = {}       # اللوحة الحالية لكل مستخدم: كل الخطوات بتحصل فيها


async def panel(bot, uid, text, markup=None, fresh=False, reply_to=None):
    """يعرض الشاشة في اللوحة الحالية. fresh = لوحة جديدة تحت، والقديمة تتمسح."""
    old = panels.get(uid)
    if old and not fresh and not reply_to and await edit(old, text, markup):
        return old
    if old:
        await remove(old)
    if len(panels) > 20000:
        panels.clear()
    panels[uid] = await bot.send_message(uid, text, reply_markup=markup, reply_parameters=ReplyParameters(
        reply_to, allow_sending_without_reply=True) if reply_to else None)
    return panels[uid]


async def step(message, text, markup=None):
    """المستخدم كتب المطلوب: كلامه يتمسح، والرد يظهر في نفس اللوحة."""
    await remove(message)
    return await panel(message.get_bot(), message.chat_id, text, markup)


async def remove(message):
    try:
        await message.delete()
    except TelegramError:
        pass


async def used(bot, uid):
    """عملية ناجحة: تتحسب للمستخدم، وأول مرة تتحسب كمان للي دعاه."""
    await db(store.count, uid)
    by = await db(store.confirm_invite, uid)
    if by and await invites_on():
        try:
            await bot.send_message(by, T.INVITE_GOOD.format(balance=balance(await db(store.invite_stats, by, default={}))),
                                   disable_notification=True)
        except TelegramError:
            pass


def home_key(*rows):
    return keyboard(*rows, [(T.B_HOME, 'go:home')])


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
async def home_screen(uid):
    state = await db(store.state, uid, default=ON)
    return T.HOME, keyboard(
        [(T.K_PANEL, 'o:home', RED)] if OWNER and uid == OWNER else [],
        [(T.B_DOWNLOAD, 'go:dl')], *sections(),
        [(T.B_PHONE, 'go:phone'), (T.B_QR, 'go:qr')], [(T.B_CALC, 'go:calc'), (T.B_GUIDE, 'go:guide')],
        ([(T.B_EMAIL, 'go:email', GREEN)] + ([(T.B_MY_PLAN, 'e:me', BLUE)] if box.READY and uid != OWNER else []))
        if box.READY or OWNER and uid == OWNER else [],
        [(T.B_INVITE, 'go:invite', GREEN)] if await invites_on() else [],
        [(T.B_CHANNELS, 'go:channels', BLUE)],
        [(T.B_SHARE, 'go:share', None), (T.B_CONTACT, 'go:contact', None)],
        [(T.B_NOTIFY_OFF, 'go:notify', RED) if state == MUTED else (T.B_NOTIFY_ON, 'go:notify', None)])


share = {'bot': ''}      # بيتظبط أول ما البوت يعرف يوزره


def share_screen(uid, invite=False):
    """المشاركة في أي مكان. لينك الدعوة بيتحسب لصاحبه."""
    ref = str(uid) if invite else ''
    link = bot_link(ref)
    text, address = quote(T.SHARE_TEXT), quote(link, safe='')
    host = os.environ.get('RENDER_EXTERNAL_URL', '').rstrip('/')
    rows = [[button(T.B_SHARE_WA, f"https://wa.me/?text={quote(T.SHARE_TEXT + chr(10) + link, safe='')}", GREEN),
             button(T.B_SHARE_FB, f'https://www.facebook.com/sharer/sharer.php?u={address}', BLUE)],
            [button(T.B_SHARE_TG, f'https://t.me/share/url?url={address}&text={text}', BLUE),
             button(T.B_SHARE_X, f'https://x.com/intent/post?text={text}&url={address}', None)]]
    if host.startswith('https://'):
        rows.append([button(T.B_SHARE_ANY, f'{host}/share' + (f'?r={ref}' if ref else ''), GREEN)])
    rows.append([InlineKeyboardButton(T.B_SHARE_COPY, copy_text=CopyTextButton(link))])
    rows.append([button(T.B_BACK, 'go:invite' if invite else 'go:home', None)])
    return (T.SHARE_INVITE if invite else T.SHARE).format(link=link), InlineKeyboardMarkup(rows)


def sections():
    return ([(T.B_VIDEO, 'go:video'), (T.B_SOUND, 'go:sound')], [(T.B_PHOTO, 'go:photo'), (T.B_FILES, 'go:files')])


def tools_menu(back='go:home'):
    return keyboard([(T.B_TRIM, 't:trim'), (T.B_SPLIT, 't:split')],
                    [(T.B_SHRINK, 't:shrink'), (T.B_SPEED, 't:speed')],
                    [(T.B_GIF, 't:gif'), (T.B_FRAME, 't:frame')],
                    [(T.B_MUTE, 't:mute', RED), (T.B_AUDIO, 't:mp3', GREEN)],
                    [(T.B_HOME if back == 'go:home' else T.B_BACK, back, None)])


def sound_menu():
    return keyboard([(T.B_AUDIO, 's:mp3', GREEN), (T.B_VOICE, 's:voice')], [(T.B_TRIM, 's:trim'), (T.B_FAST, 's:fast')],
                    [(T.B_HOME, 'go:home')])


def under_video(uid=0, url=None):
    audio = f'a:{remember(uid, [url])}' if url else 'a:-'
    return keyboard([(T.B_AUDIO, audio), (T.B_TOOLS, 'v:tools')], *[[(*b, None)] for b in T.BUTTONS], [(T.B_HOME, 'go:home')])


# ---------- الحماية: الاشتراك والحد اليومي ----------
members = {}      # آخر مرة اتأكدنا إن المستخدم مشترك
asked = {}        # آخر مرة طلبنا منه يشترك، عشان الألبوم ما يطلّعش الرسالة 10 مرات


async def force_on():
    """شغال من الأول، والمالك يقفله من لوحة التحكم."""
    return await db(store.get, 'force', '1', default='') == '1'


def join_screen(missing):
    """missing: [(العنوان, اللينك)] للقنوات اللي لسه ما اشتركش فيها."""
    return T.JOIN if len(missing) == 1 else T.JOIN_MANY, keyboard(*[[(title, link, BLUE)] for title, link in missing],
                                                                  [(T.B_JOINED, 'go:joined')])


async def must_join(bot, uid, fresh=False):
    """قناة البوت لو شغالة، وقنوات اللي دخل من لينكه."""
    wanted = [(T.CHANNEL, T.B_JOIN, f"https://t.me/{T.CHANNEL.lstrip('@')}")] if await force_on() else []
    wanted += [(chat, T.B_JOIN_NAMED.format(title=title[:40]), link) for chat, title, link in await db(store.visit_channels, uid, default=[])]
    return [(title, link) for chat, title, link in wanted if not await joined(bot, uid, chat, fresh)]


async def gate(update: Update, context: Context):
    """أي رسالة أو ضغطة في الخاص: لازم يكون مشترك في القناة، ولو خرج منها نطلبها تاني."""
    user, chat, query = update.effective_user, update.effective_chat, update.callback_query
    if not user or user.id == OWNER or not chat or chat.type != 'private' or not (update.message or query):
        return
    if query and query.data in ('go:joined', 'go:mute'):
        return
    missing = await must_join(context.bot, user.id)
    if not missing:
        return
    if query:
        await query.answer()
    if update.message and update.message.text == '/start pm':      # نفتكر إنه جاي من الشات، ونرجّعه بعد الاشتراك
        context.user_data['from_pm'] = True
    if time.time() - asked.get(user.id, 0) > 3:
        if len(asked) > 5000:
            asked.clear()
        asked[user.id] = time.time()
        text, markup = join_screen(missing)
        await panel(context.bot, user.id, text, markup, fresh=True)
    raise ApplicationHandlerStop


async def joined(bot, uid, chat, fresh=False):
    if not fresh and time.time() - members.get((chat, uid), 0) < 60:
        return True
    try:
        member = await bot.get_chat_member(chat, uid)
    except TelegramError as error:
        log.warning("الاشتراك الإجباري: %s", error)
        return True    # المشكلة من عندنا، ما نوقفش المستخدم
    if member.status in ('member', 'administrator', 'creator') or getattr(member, 'is_member', False):
        if len(members) > 20000:
            members.clear()
        members[chat, uid] = time.time()
        return True
    members.pop((chat, uid), None)
    return False


async def blocked_by(bot, uid):
    """يرجّع (الرسالة, الزراير) لو المستخدم لازم يستنى، وإلا None."""
    await db(store.seen, uid)
    if uid == OWNER:
        return None
    missing = await must_join(bot, uid)
    if missing:
        return join_screen(missing)
    if await db(store.used_today, uid, default=0) >= T.DAILY_LIMIT:
        return T.LIMIT.format(limit=T.DAILY_LIMIT), None
    return None


# ---------- الأوامر ----------
greeted = set()      # اللوحة القديمة بتتشال من عند المالك مرة واحدة مع كل تشغيل


async def hide_keys(bot):
    """يشيل اللوحة اللي كانت تحت الشاشة. كل الزراير بقت جوه الشات."""
    if OWNER in greeted:
        return
    try:
        note = await bot.send_message(OWNER, T.KEYS_GONE, reply_markup=ReplyKeyboardRemove(), disable_notification=True)
        greeted.add(OWNER)
        await remove(note)
    except TelegramError as error:
        log.warning("شيل اللوحة: %s", error)


async def start(update: Update, context: Context):
    uid, bot = update.effective_user.id, context.bot
    await drop_ask(bot, uid, context)
    from_chat = context.args == ['pm'] or context.user_data.get('from_pm')
    context.user_data.clear()
    await lock_vault(bot, uid)
    await db(store.seen, uid)
    if OWNER and uid == OWNER:
        await hide_keys(bot)
    if from_chat and OWNER and uid != OWNER:
        await back_to_chat(bot, uid)
        return
    await panel(bot, uid, *await home_screen(uid), fresh=True)


async def show_help(update: Update, context: Context):
    await panel(context.bot, update.effective_user.id, T.WELCOME, home_key(), fresh=True)


async def show_id(update: Update, context: Context):
    await update.message.reply_text(f"<code>{update.effective_user.id}</code>")


async def wake(update: Update, context: Context):
    """الرسالة نفسها هي اللي بتصحّي السيرفر، والرد بيأكد إنه صحي."""
    await update.message.reply_text(T.AWAKE)


async def qr_command(update: Update, context: Context):
    text = update.message.text.partition(' ')[2].strip()
    if text:
        await send_qr(update.message, text)
    else:
        context.user_data['wait'] = ('qr',)
        await step(update.message, T.QR_ASK, home_key())


async def phone_command(update: Update, context: Context):
    text = update.message.text.partition(' ')[2].strip()
    context.user_data['wait'] = ('phone',)
    if text:
        await send_phone(update.message, text)
    else:
        await step(update.message, T.PHONE_ASK, home_key())


async def send_phone(message, text):
    """بيانات الرقم نفسه بس، والرقم مش بيتحفظ. ويقدر يكتب رقم تاني على طول."""
    found = phone.check(text[:40])
    home = [InlineKeyboardButton(T.B_HOME, callback_data='go:home')]
    if not found:
        await step(message, T.PHONE_BAD, InlineKeyboardMarkup([home]))
        return
    rows = [[button(T.B_WHATSAPP, f"https://wa.me/{found['full'][1:]}", GREEN)]] if found['mobile'] else []
    rows.append([InlineKeyboardButton(T.B_COPY, copy_text=CopyTextButton(found['full']), style=BLUE),
                 InlineKeyboardButton(T.B_AGAIN, callback_data='go:phone', style=BLUE)])
    await step(message, T.PHONE_CARD.format(**found, whatsapp=T.PHONE_WHATSAPP if found['mobile'] else ''), InlineKeyboardMarkup(rows + [home]))


async def send_qr(message, text):
    if len(text) > 500:
        await step(message, T.QR_LONG, home_key())
        return
    image = io.BytesIO()
    segno.make(text, micro=False).save(image, kind='png', scale=12, border=4)
    image.seek(0)
    await message.get_bot().send_photo(message.chat_id, image, caption=T.QR_READY,
                                       reply_markup=home_key([(T.B_AGAIN_QR, 'go:qr')]))
    await remove(message)
    if message.chat_id in panels:
        await remove(panels.pop(message.chat_id))


async def pdf_command(update: Update, context: Context):
    status = await step(update.message, T.PDF_START, home_key())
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
    if wait and wait[0] in ('calc', 'pin', 'reset', 'code', 'word', 'newword') and not re.search(r'https?://', text):
        await on_calc(message, context, wait, text)
        return
    if wait and wait[0] in ('mailuser', 'mailpass') and uid == OWNER and message.text:
        await read_mailbox(message, context, wait, text)
        return
    if wait and wait[0] == 'send' and uid == OWNER:
        await confirm_send(message, context, wait[1])
        return
    if wait and wait[0] in ('contact', 'reply'):
        await pass_message(message, context, wait)
        return
    if wait and wait[0] == 'wallet' and message.text:
        await read_wallet(message, context, wait[1])
        return
    if wait and wait[0] == 'sticker' and message.text and not re.search(r'https?://', text):
        await sticker_words(message, context, wait, text)
        return
    if wait and wait[0] == 'email' and message.text and not re.search(r'https?://', text):
        await make_email(message, context, text)
        return
    if wait and wait[0] == 'find' and uid == OWNER and message.text and not re.search(r'https?://', text):
        await step(message, *await find_screen(text))      # يفضل مستني، عشان يقدر يبحث تاني على طول
        return
    if wait and wait[0] == 'who' and uid == OWNER:
        person = await db(store.person, text)
        if not person or person['id'] == OWNER:
            await step(message, T.ONE_MISSING, keyboard([(T.B_FROM_LIST, 'o:users:0')], [(T.B_BACK, 'o:send', None)]))
        elif person['state'] != ON:
            await step(message, T.ONE_OFF, keyboard([(T.B_BACK, 'o:send', None)]))
        else:
            context.user_data['wait'] = ('send', person['id'])
            await step(message, T.SEND_ASK.format(target=label(person)), keyboard([(T.B_BACK, 'o:send', None)]))
        return
    if private and not re.search(r'https?://', text) and (
            wait and wait[0] == 'phone' or not wait and re.fullmatch(r'\+?[\d\s()\-]{8,22}', text.strip())):
        context.user_data['wait'] = ('phone',)
        await send_phone(message, text)
        return
    if wait and wait[0] == 'qr':
        context.user_data.pop('wait')
        await send_qr(message, text)
        return
    if wait and wait[0] == 'trim' and not re.search(r'https?://', text):
        times, limit = media.parse_range(text), 10 if wait[2] == 'cut' else 3
        if not times or times[1] - times[0] > limit * 60:
            await remove(message)
            await edit(wait[3], T.TRIM_LONG.format(limit=limit) if times else T.TRIM_BAD,
                       keyboard([(T.B_BACK, 's:menu' if wait[2] == 'cut' else 't:menu')]))
            return
        context.user_data.pop('wait')
        await remove(message)
        await edit(wait[3], T.WORKING)
        await run_tool(context.bot, message.chat_id, uid, wait[3], wait[1], wait[2], times)
        return
    if wait and wait[0] == 'pages' and not re.search(r'https?://', text):
        pages = docs.parse_pages(text)
        if not pages:
            await remove(message)
            await edit(wait[2], T.PAGES_BAD, keyboard([(T.B_BACK, 'f:menu')]))
            return
        context.user_data.pop('wait')
        await remove(message)
        await edit(wait[2], T.WORKING)
        await run_doc(context.bot, message.chat_id, uid, wait[2], [wait[1]], 'pages', pages)
        return
    urls = list(dict.fromkeys(re.findall(r'https?://[^\s<>"]+', text)))
    if not urls:
        if private:
            await panel(context.bot, uid, T.NO_LINK, home_key(), fresh=True)
        return
    context.user_data.pop('wait', None)
    stop = await blocked_by(context.bot, uid)
    if stop:
        if private:
            await panel(context.bot, uid, stop[0], stop[1] or home_key(), fresh=True)
        else:
            await message.reply_text(stop[0], reply_markup=stop[1])
        return
    note = T.ONLY_FIRST.format(limit=MAX_LINKS) if len(urls) > MAX_LINKS else ''
    urls = urls[:MAX_LINKS]
    title = T.CHOOSE_ONE if len(urls) == 1 else T.CHOOSE_MANY.format(count=len(urls))
    key = remember(uid, urls)
    if private:
        await panel(context.bot, uid, title + note, quality_menu(key), fresh=True)
    else:
        await message.reply_text(title + note, reply_markup=quality_menu(key, home=False))


def quality_menu(key, home=True):
    return keyboard([(T.B_HIGH, f'd:h:{key}')],
                    [(T.B_MEDIUM, f'd:m:{key}'), (T.B_LOW, f'd:l:{key}')],
                    [(T.B_AUDIO, f'd:a:{key}'), (T.B_COVER, f'd:c:{key}', None)],
                    [(T.B_HOME, 'go:home')] if home else [])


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
    if wait and wait[0] == 'sticker':          # صورة جديدة، فالقديمة خلاص
        context.user_data.pop('wait')
    uid, file = update.effective_user.id, message.message_id

    async def show(text, markup, reply=True):
        await panel(context.bot, uid, text, markup, fresh=True, reply_to=file if reply else None)

    if photo_of(message):
        if context.user_data.get('pdf') or message.media_group_id:
            await collect_page(message, context)
        else:
            await show(T.PHOTO, photo_menu())
    elif video_of(message):
        await show(T.TOOLS, tools_menu())
    elif audio_of(message):
        await show(T.SOUND, sound_menu())
    elif not docs.READY:
        await show(T.DOC_OFF, home_key(), False)
    elif kind_of(message.document) == '.pdf':
        if context.user_data.get('merge'):
            await collect_pdf(message, context)
        else:
            await show(T.DOC_PDF, pdf_menu())
    elif kind_of(message.document):
        await show(T.DOC_OFFICE, home_key([(T.B_MAKE_PDF, 'f:topdf')]))
    else:
        await show(T.DOC_UNKNOWN, home_key(), False)


def photo_menu():
    return home_key([(T.B_OCR, 'p:ocr', GREEN), (T.B_READ_QR, 'p:qr')], [(T.B_STICKER, 'p:sticker'), (T.B_TO_PDF, 'p:pdf')])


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
                await bot.send_photo(chat_id, f, caption=f'<b>{title}</b>' if title else None, write_timeout=120,
                                     reply_markup=home_key())
            return
        common = {'caption': caption, 'duration': int(seconds) or None, 'read_timeout': 120, 'write_timeout': 180}
        with open(path, 'rb') as f:
            if mode == 'a':
                await bot.send_audio(chat_id, f, title=(info.get('title') or T.B_AUDIO)[:60], filename='audio.mp3',
                                     reply_markup=home_key(), **common)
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
            await edit(status, stop[0], stop[1] or home_key())
            return
        under = under_video(uid, urls[0]) if has_file(status) else None
        errors = []
        for number, url in enumerate(urls, 1):
            part = T.PART.format(number=number, total=len(urls)) if len(urls) > 1 else ''
            await edit(status, T.PREPARING.format(part=part))
            try:
                async with slots:
                    await deliver(bot, chat_id, uid, url, mode, status, part)
                await used(bot, uid)
            except Exception as error:
                log.warning("فشل التحميل: %s: %s", type(error).__name__, str(error)[:300])
                errors.append((f'{number}. ' if part else '') + media.explain(error))
        if errors:
            await edit(status, T.FAILED.format(reason='\n'.join(errors)), under or quality_menu(key))
        else:
            await finish(status, under)
    finally:
        busy.discard(uid)


# ---------- أدوات الفيديو ----------
async def on_under_video(update: Update, context: Context):
    """الزرارين اللي تحت الفيديو: الصوت والأدوات."""
    query = update.callback_query
    uid, chat_id = query.from_user.id, query.message.chat.id
    video = video_of(query.message)
    if query.data == 'v:tools':
        if video and (video.file_size or 0) > TOOL_BYTES:
            await query.answer(T.FILE_BIG[:200], show_alert=True)
            return
        await query.answer()
        await edit(query.message, T.TOOLS, tools_menu('v:back'))
        return
    if query.data == 'v:back':
        await query.answer()
        context.user_data.pop('wait', None)
        await finish(query.message)
        return
    if video and (video.file_size or 0) <= TOOL_BYTES:
        if uid in busy:
            await query.answer(T.BUSY, show_alert=True)
            return
        await query.answer()
        await edit(query.message, T.WORKING)
        await run_tool(context.bot, chat_id, uid, query.message, video, 'mp3')
    else:
        await download(query, context, 'a', query.data[2:], query.message)


async def on_tool(update: Update, context: Context):
    query = update.callback_query
    kind, name, *rest = query.data.split(':')
    original = query.message if has_file(query.message) else query.message.reply_to_message
    video = audio_of(original) if kind == 's' else video_of(original)
    main = (T.SOUND, sound_menu()) if kind == 's' else (T.TOOLS, tools_menu('v:back' if original is query.message else 'go:home'))
    if not video:
        await query.answer(T.FILE_GONE, show_alert=True)
        return
    if query.from_user.id in busy:
        await query.answer(T.BUSY, show_alert=True)
        return
    await query.answer()
    if (video.file_size or 0) > TOOL_BYTES:
        await edit(query.message, T.FILE_BIG, home_key())
    elif name == 'menu':
        context.user_data.pop('wait', None)
        await edit(query.message, *main)
    elif name == 'trim':
        context.user_data['wait'] = ('trim', video, 'cut' if kind == 's' else 'trim', query.message)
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
        await edit(status, T.BUSY, home_key())
        return
    busy.add(uid)
    try:
        stop = await blocked_by(bot, uid)
        if stop:
            await edit(status, stop[0], stop[1] or home_key())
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
                            await bot.send_photo(chat_id, f, write_timeout=120, reply_markup=home_key())
                        elif name == 'voice':
                            await bot.send_voice(chat_id, f, reply_markup=home_key(), **common)
                        elif name in ('mp3', 'cut', 'fast'):
                            await bot.send_audio(chat_id, f, title=T.B_AUDIO, filename='audio.mp3',
                                                 caption=T.CAPTION, reply_markup=home_key(), **common)
                        elif name == 'gif':
                            await bot.send_animation(chat_id, f, width=width, height=height, reply_markup=home_key(), **common)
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
        await used(bot, uid)
        await finish(status)
    except media.Problem as error:
        await edit(status, str(error), menu_for(status))
    except Exception as error:
        log.warning("أداة %s: %s: %s", name, type(error).__name__, str(error)[:300])
        slow = isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
        await edit(status, T.E_SLOW if slow else T.TOOL_FAILED, menu_for(status))
    finally:
        busy.discard(uid)


def menu_for(status):
    """الزراير المناسبة بعد خطأ، عشان يجرّب حاجة تانية من نفس الرسالة."""
    if has_file(status):
        return tools_menu('v:back')
    original = status.reply_to_message
    return (tools_menu() if video_of(original) else sound_menu() if audio_of(original) else photo_menu() if photo_of(original)
            else pdf_menu() if original and kind_of(original.document) == '.pdf' else home_key())


async def send_long(bot, chat_id, head, text, status):
    """النص القصير في نفس الرسالة، والطويل ملف."""
    if len(text) <= 3000:
        await edit(status, f'{head}\n\n<blockquote>{html.escape(text)}</blockquote>', home_key())
        return True
    await bot.send_document(chat_id, io.BytesIO(text.encode('utf-8-sig')), filename='text.txt', caption=head,
                            reply_markup=home_key())
    return False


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
            await panel(bot, user.id, T.REPLY_DONE, home_key(), fresh=True)
        except TelegramError:
            await panel(bot, user.id, T.REPLY_FAIL, home_key(), fresh=True)
        return
    if time.time() - contacts.get(user.id, 0) < 60:
        await panel(bot, user.id, T.CONTACT_WAIT, home_key(), fresh=True)
        return
    contacts[user.id] = time.time()
    if len(contacts) > 5000:
        contacts.clear()
    try:
        if await relay(bot, message):          # في الخانة من غير إشعار. الأنواع اللي ما بتتحفظش تروح للشات زي الأول
            await panel(bot, user.id, T.CONTACT_SENT, home_key(), fresh=True)
            return
        await bot.send_message(OWNER, T.CONTACT_NEW.format(
            name=html.escape(user.full_name), username=f'@{user.username}' if user.username else '', id=user.id))
        await bot.copy_message(OWNER, message.chat_id, message.message_id,
                               reply_markup=keyboard([(T.B_REPLY, f'o:reply:{user.id}', GREEN)]))
        await panel(bot, user.id, T.CONTACT_SENT, home_key(), fresh=True)
    except TelegramError as error:
        log.warning("كلّمنا: %s", error)
        await panel(bot, user.id, T.CONTACT_OFF, home_key(), fresh=True)


# ---------- الصور ----------
async def collect_page(message, context):
    pdf = context.user_data.setdefault('pdf', {'files': [], 'status': None, 'lock': asyncio.Lock()})
    photo = photo_of(message)
    if len(pdf['files']) < MAX_PAGES and (photo.file_size or 0) <= TOOL_BYTES:
        pdf['files'].append((message.message_id, photo.file_id))
    count = len(pdf['files'])
    await asyncio.sleep(SETTLE)           # الألبوم بيوصل صورة صورة، فنستنى آخر واحدة ونكتب مرة
    async with pdf['lock']:
        if len(pdf['files']) != count or pdf.get('shown') == count:
            return
        pdf['shown'] = count
        text = T.PDF_FULL if count >= MAX_PAGES else T.PDF_COUNT.format(count=count)
        pdf['status'] = await panel(context.bot, message.chat_id, text, home_key([(T.B_PDF_DONE, 'p:make')]), fresh=True)


SETTLE = 0.8


def sticker_text(shape, note=''):
    return (f'{note}\n\n' if note else '') + T.STICKER_TEXT.format(limit=sticker.MAX_TEXT), keyboard(
        [(T.B_ST_PLAIN, f'p:plain:{shape}', GREEN)], [(T.B_BACK, 'p:sticker', None)])


async def sticker_words(message, context, wait, text):
    """المستخدم كتب الكلام اللي على الستيكر."""
    _, shape, file_id, status = wait
    await remove(message)
    words = sticker.clean_text(text)
    if not words or len(words) > sticker.MAX_TEXT:
        await edit(status, *sticker_text(shape, T.STICKER_LONG.format(limit=sticker.MAX_TEXT) if words else T.STICKER_NO_TEXT))
        return
    if message.from_user.id in busy:
        return
    context.user_data.pop('wait', None)
    await make_sticker(context.bot, message.from_user.id, status, file_id, shape, words)


async def make_sticker(bot, uid, status, file_id, shape, text=''):
    busy.add(uid)
    try:
        stop = await blocked_by(bot, uid)
        if stop:
            await edit(status, stop[0], stop[1] or home_key())
            return
        await edit(status, T.WORKING)
        async with slots, office:            # القص بياخد رام، فواحدة في المرة
            with media.workspace() as folder:
                source = os.path.join(folder, 'image')
                await (await bot.get_file(file_id)).download_to_drive(source)
                out = await asyncio.to_thread(sticker.make, source, os.path.join(folder, 's.webp'), folder, shape, text)
                with open(out, 'rb') as f:
                    sent = await bot.send_sticker(status.chat.id, f, reply_markup=home_key())
        try:
            if HOST.startswith('https://'):      # اللينك محتاج رقم الستيكر، وده بيتعرف بعد الإرسال
                await sent.edit_reply_markup(home_key([(T.B_ST_WA, sticker_link(sent.sticker.file_id), GREEN)]))
        except TelegramError as error:
            log.warning("زرار واتساب: %s", error)
        await used(bot, uid)
        await remove(status)
    except media.Problem as error:
        await edit(status, str(error), keyboard([(T.B_BACK, 'p:sticker', None)]))
    except Exception as error:
        log.warning("الستيكر: %s: %s", type(error).__name__, str(error)[:300])
        await edit(status, T.TOOL_FAILED, menu_for(status))
    finally:
        busy.discard(uid)


# ---------- تصدير الستيكر لواتساب ----------
def sticker_sign(file_id):
    return hmac.new(HOOK_SECRET.encode(), f'sticker:{file_id}'.encode(), hashlib.sha256).hexdigest()[:24]


def sticker_link(file_id, page=''):
    return f'{HOST}/sticker{page}?f={quote(file_id, safe="")}&s={sticker_sign(file_id)}'


STICKER_PAGE = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>%(title)s</title><style>body{margin:0;min-height:100vh;display:grid;place-content:center;justify-items:center;
gap:16px;padding:24px;box-sizing:border-box;background:#0b4f56;color:#fff;font:17px/1.6 -apple-system,system-ui,sans-serif;text-align:center}
h1{margin:0;font-size:26px}p{margin:0;max-width:340px}img{width:min(70vw,280px);height:auto}
button,a{display:block;box-sizing:border-box;width:min(86vw,340px);border:0;border-radius:14px;padding:16px;font:700 19px -apple-system,system-ui,sans-serif;
color:#06270f;background:#25d366;text-decoration:none}a{background:#ffffff26;color:#fff}button:disabled{opacity:.6}</style>
<h1>%(title)s</h1><img src="%(webp)s" alt=""><button id="s" disabled>%(share)s</button><a href="%(png)s" download="sticker.png">%(save)s</a>
<p id="m" role="status">%(note)s</p><script>const b=document.getElementById('s'),m=document.getElementById('m');let file;
fetch(%(data)s).then(r=>{if(!r.ok)throw 0;return r.blob()}).then(x=>{file=new File([x],'sticker.webp',{type:'image/webp'})}).catch(()=>{}).finally(()=>{b.disabled=false});
b.onclick=async()=>{if(!file||!navigator.canShare||!navigator.canShare({files:[file]})){m.textContent=%(old)s;return}
try{await navigator.share({files:[file]})}catch(e){if(e.name!=='AbortError')m.textContent=%(old)s}}</script></html>"""


def sticker_file():
    """ملف الستيكر من تليجرام، لو اللينك طالع من البوت فعلًا."""
    file_id = request.args.get('f', '')
    if not hmac.compare_digest(request.args.get('s', '').encode(), sticker_sign(file_id).encode()):
        return None
    try:
        with urllib.request.urlopen(f'https://api.telegram.org/bot{TOKEN}/getFile?file_id={quote(file_id, safe="")}', timeout=20) as page:
            path = json.load(page)['result']['file_path']
        with urllib.request.urlopen(f'https://api.telegram.org/file/bot{TOKEN}/{quote(path)}', timeout=20) as page:
            return page.read(1_000_000)
    except (OSError, ValueError, KeyError) as error:
        log.warning("ملف الستيكر: %s", type(error).__name__)
        return None


@app_flask.route('/sticker')
def sticker_page():
    file_id = request.args.get('f', '')
    if not hmac.compare_digest(request.args.get('s', '').encode(), sticker_sign(file_id).encode()):
        return T.WA_GONE, 404
    webp, png = sticker_link(file_id, '.webp').removeprefix(HOST), sticker_link(file_id, '.png').removeprefix(HOST)
    return STICKER_PAGE % {'title': T.WA_TITLE, 'share': T.WA_SHARE, 'save': T.WA_SAVE, 'note': T.WA_NOTE, 'old': json.dumps(T.WA_OLD),
                           'webp': html.escape(webp), 'png': html.escape(png), 'data': json.dumps(webp).replace('<', '\\u003c')}


@app_flask.route('/sticker.webp')
@app_flask.route('/sticker.png')
def sticker_data():
    data = sticker_file()
    if not data:
        return T.WA_GONE, 404
    kind = request.path.rpartition('.')[2]
    if kind == 'png':
        out = io.BytesIO()
        with media.Image.open(io.BytesIO(data)) as image:
            image.save(out, 'PNG')
        data = out.getvalue()
    return Response(data, mimetype=f'image/{kind}', headers={'Cache-Control': 'private, max-age=600'})


async def on_photo_tool(update: Update, context: Context):
    query = update.callback_query
    uid, bot, status = query.from_user.id, context.bot, query.message
    name = query.data[2:]
    photo = photo_of(status.reply_to_message)
    context.user_data.pop('wait', None)
    step_, _, shape = name.partition(':')
    if step_ in ('sticker', 'shape', 'plain'):
        if not photo or (photo.file_size or 0) > TOOL_BYTES:
            await query.answer(T.FILE_GONE, show_alert=True)
        elif uid in busy:
            await query.answer(T.BUSY, show_alert=True)
        elif step_ == 'plain':
            await query.answer()
            await make_sticker(bot, uid, status, photo.file_id, shape)
        else:
            await query.answer()
            if step_ == 'shape':
                context.user_data['wait'] = ('sticker', shape, photo.file_id, status)
            await edit(status, *(sticker_text(shape) if step_ == 'shape' else (T.STICKER_SHAPE, keyboard(
                [(T.B_ST_CUT, 'p:shape:cut', GREEN)], [(T.B_ST_SQUARE, 'p:shape:square'), (T.B_ST_FULL, 'p:shape:full')],
                [(T.B_BACK, 'p:menu', None)]))))
        return
    if name == 'menu':
        await query.answer()
        await edit(status, T.PHOTO, photo_menu())
        return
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
    if name in ('ocr', 'qr') and (not photo or (photo.file_size or 0) > TOOL_BYTES):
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
            await edit(status, stop[0], stop[1] or home_key())
            return
        await edit(status, T.WORKING)
        async with slots:
            with media.workspace() as folder:
                source = os.path.join(folder, 'image')
                if name in ('ocr', 'qr'):
                    await (await bot.get_file(photo.file_id)).download_to_drive(source)
                    if name == 'ocr':
                        async with office:
                            text = await asyncio.to_thread(docs.ocr, source)
                        if len(re.findall(r'\w', text)) < 2:
                            raise media.Problem(T.OCR_NONE)
                    else:
                        text = await asyncio.to_thread(media.read_qr, source)
                    if await send_long(bot, status.chat.id, T.OCR_HEAD if name == 'ocr' else T.QR_FOUND, text, status):
                        await used(bot, uid)
                        return
                else:
                    context.user_data.pop('pdf', None)
                    out = os.path.join(folder, 'images.pdf')
                    for _, file_id in sorted(pdf['files']):
                        await (await bot.get_file(file_id)).download_to_drive(source)
                        await asyncio.to_thread(media.add_page, source, out)
                    with open(out, 'rb') as f:
                        await bot.send_document(status.chat.id, f, filename='images.pdf', write_timeout=180, reply_markup=home_key(),
                                                caption=T.PDF_READY.format(count=len(pdf['files'])))
        await used(bot, uid)
        await remove(status)
    except media.Problem as error:
        await edit(status, str(error), menu_for(status))
    except Exception as error:
        log.warning("أداة الصور: %s: %s", type(error).__name__, str(error)[:300])
        await edit(status, T.TOOL_FAILED, menu_for(status))
    finally:
        busy.discard(uid)


# ---------- الملفات ----------
def pdf_menu():
    return keyboard([(T.B_WORD, 'f:word'), (T.B_TEXT, 'f:text')], [(T.B_IMAGES, 'f:images'), (T.B_COMPRESS, 'f:compress')],
                    [(T.B_PAGES, 'f:pages'), (T.B_MERGE, 'f:merge')], [(T.B_HOME, 'go:home')])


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
    count = len(merge['files'])
    await asyncio.sleep(SETTLE)
    async with merge['lock']:
        if len(merge['files']) != count or merge.get('shown') == count:
            return
        merge['shown'] = count
        merge['status'] = await panel(context.bot, message.chat_id, T.MERGE_COUNT.format(count=count, limit=docs.MAX_MERGE),
                                      home_key([(T.B_MERGE_DONE, 'f:make')]), fresh=True)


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
        await edit(status, T.FILE_BIG.split('\n')[0], home_key())
    elif name == 'menu':
        context.user_data.pop('wait', None)
        await edit(status, T.DOC_PDF, pdf_menu())
    elif name == 'pages':
        context.user_data['wait'] = ('pages', document, status)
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
        await edit(status, T.BUSY, home_key())
        return
    busy.add(uid)
    try:
        stop = await blocked_by(bot, uid)
        if stop:
            await edit(status, stop[0], stop[1] or home_key())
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
                        await bot.send_document(chat_id, f, filename=stem + os.path.splitext(result)[1], caption=note, reply_markup=home_key(),
                                                read_timeout=120, write_timeout=180)
        await used(bot, uid)
        await remove(status)
    except media.Problem as error:
        await edit(status, str(error), menu_for(status))
    except Exception as error:
        log.warning("أداة الملفات %s: %s: %s", name, type(error).__name__, str(error)[:300])
        slow = isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
        await edit(status, T.E_SLOW if slow else T.DOC_FAILED, menu_for(status))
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
        await step(message, T.RESET_PHONE, home_key())      # الكتابة مش مقبولة، المشاركة بس
        return
    if wait[0] == 'code':
        await reset_code(message, context, typed)
        return
    if wait[0] == 'word':
        await reset_word(message, context, text)
        return
    if wait[0] == 'newword':
        await new_word(message, context, wait[1], text)
        return
    if lock and text.strip() in T.VAULT_WORDS:
        await step(message, T.VAULT_HAVE, home_key())
        return
    if lock and text.strip() in T.VAULT_FORGOT_WORDS:
        await start_reset(message, context)
        return
    if text.strip() in T.VAULT_WORDS:
        if not (store.permanent or saved['ready']):
            await step(message, T.VAULT_OFF, home_key())
            return
        context.user_data['wait'] = ('pin', None, None)
        await step(message, T.VAULT_NEW, home_key())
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
    await step(message, T.CALC_RESULT.format(text=html.escape(text.strip()[:120]), result=result) if result else T.CALC_BAD, home_key())


async def new_pin(message, context, wait, typed):
    """رقم سري جديد: لخزنة جديدة، أو تغيير لخزنة مفتوحة."""
    uid, (_, first, key) = message.from_user.id, wait
    if not re.fullmatch(r'\d{6,16}', typed):
        await step(message, T.VAULT_PIN_BAD, home_key())
        return
    if first is None:
        context.user_data['wait'] = ('pin', typed, key)
        await step(message, T.VAULT_AGAIN, home_key())
        return
    if first != typed:
        context.user_data['wait'] = ('pin', None, key)
        await step(message, T.VAULT_DIFFERENT, home_key())
        return
    context.user_data.pop('wait', None)
    new = key is None
    if new and await asyncio.to_thread(store.vault_lock, uid):
        return
    key = key or os.urandom(32)
    await asyncio.to_thread(store.set_vault_lock, uid, await asyncio.to_thread(vault.wrap, typed, key))
    await save_backup(context.bot)
    await remove(message)
    await open_vault(context.bot, uid, key, T.VAULT_READY if new else T.VAULT_CHANGED)
    if new and vault.SECRET:
        await edit(open_vaults[uid]['menu'], f'{T.VAULT_READY}\n\n{T.RESCUE_ASK}', keyboard(
            [(T.B_RESCUE_YES, 'v:rescue', GREEN)], [(T.B_RESCUE_NO, 'v:home', None)]))


# ---------- استرجاع الرقم السري ----------
reset_tries, reset_codes = {}, {}


def owner_or_no_keys(uid):
    return ReplyKeyboardRemove()


async def ask_number(bot, uid, context):
    """زرار مشاركة الرقم من تليجرام، تحت خانة الكتابة."""
    note = await bot.send_message(uid, '👇', reply_markup=ReplyKeyboardMarkup(
        [[KeyboardButton(T.K_RESCUE_SHARE, request_contact=True, style=GREEN)]], resize_keyboard=True, one_time_keyboard=True))
    context.user_data['ask'] = note.message_id


async def drop_ask(bot, uid, context):
    """يشيل زرار المشاركة بعد ما يخلص أو يرجع."""
    message_id = context.user_data.pop('ask', None)
    if not message_id:
        return
    try:
        await bot.delete_message(uid, message_id)
    except TelegramError:
        pass
    await remove(await bot.send_message(uid, '✅', reply_markup=owner_or_no_keys(uid)))


async def contact_shared(update: Update, context: Context):
    """المستخدم شارك رقمه من زرار تليجرام، فالرقم مضمون إنه بتاعه."""
    message, uid, bot = update.message, update.effective_user.id, context.bot
    wait, session, contact = context.user_data.get('wait'), open_vaults.get(uid), message.contact
    if wait not in (('rescue',), ('reset',)) or wait == ('rescue',) and not session:
        return
    if contact.user_id != uid:
        await step(message, T.RESCUE_WRONG, keyboard([(T.B_BACK, 'v:home', None)]) if session else home_key())
        return
    await remove(message)
    context.user_data.pop('wait', None)
    await drop_ask(bot, uid, context)
    number = '+' + ''.join(c for c in contact.phone_number if c.isdigit())
    if wait == ('reset',):
        await reset_shared(bot, uid, context, number)
        return
    context.user_data['wait'] = ('newword', vault.phone_mark(uid, number))
    await edit(session['menu'], T.WORD_NEW, keyboard([(T.B_BACK, 'v:home', None)]))


async def start_reset(message, context):
    uid = message.from_user.id
    row = await db(store.rescue, uid)
    if not row or not vault.SECRET:
        await step(message, T.RESET_NONE, home_key())
    elif row[2] > time.time():
        await step(message, T.RESET_PENDING.format(hours=max(1, round((row[2] - time.time()) / 3600))),
                   home_key([(T.B_RESET_CANCEL, 'r:cancel', RED)]))
    else:
        context.user_data['wait'] = ('reset',)
        await step(message, T.RESET_PHONE, home_key())
        await ask_number(context.bot, uid, context)


async def reset_shared(bot, uid, context, number):
    """الرقم اللي شاركه لازم يكون نفس اللي أكده وقت التفعيل."""
    row = await db(store.rescue, uid)
    recent = [t for t in reset_tries.get(uid, []) if time.time() - t < 86400]
    if not row or len(recent) >= 5:
        await panel(bot, uid, T.RESET_MANY if row else T.RESET_NONE, home_key())
        return
    reset_tries[uid] = recent + [time.time()]
    number_mark, _, word = row[1].partition('|')
    if not vault.same(vault.phone_mark(uid, number), number_mark):
        await panel(bot, uid, T.RESET_BAD, home_key())
        return
    context.user_data['number_ok'] = time.time()
    if word:
        context.user_data['wait'] = ('word',)
        await panel(bot, uid, T.RESET_WORD, home_key([(T.B_WORD_FORGOT, 'r:late', None)]))
        return
    await reset_later(bot, uid)          # فعّل الاسترجاع قبل كلمة الأمان


async def new_word(message, context, number_mark, text):
    """آخر خطوة في تفعيل الاسترجاع."""
    uid = message.from_user.id
    session = open_vaults.get(uid)
    if not session:
        context.user_data.pop('wait', None)
        await step(message, *await home_screen(uid))
        return
    await remove(message)
    if len(re.sub(r'\s', '', text)) < 4:
        await edit(session['menu'], T.WORD_SHORT, keyboard([(T.B_BACK, 'v:home', None)]))
        return
    context.user_data.pop('wait', None)
    word = await asyncio.to_thread(vault.word_mark, uid, text[:100])
    await asyncio.to_thread(store.set_rescue, uid, vault.keep_spare(uid, session['key']), f'{number_mark}|{word}')
    await save_backup(context.bot)
    session['time'] = time.time()
    await edit(session['menu'], *await vault_screen(uid, T.RESCUE_DONE))


async def reset_word(message, context, text):
    uid = message.from_user.id
    row = await db(store.rescue, uid)
    recent = [t for t in reset_tries.get(uid, []) if time.time() - t < 86400]
    if not row or len(recent) >= 5:
        context.user_data.pop('wait', None)
        await step(message, T.RESET_MANY if row else T.RESET_NONE, home_key())
        return
    reset_tries[uid] = recent + [time.time()]
    if not vault.same(await asyncio.to_thread(vault.word_mark, uid, text[:100]), row[1].partition('|')[2]):
        await step(message, T.RESET_WORD_BAD, home_key([(T.B_WORD_FORGOT, 'r:late', None)]))
        return
    await step(message, *new_code(uid, context))


async def reset_later(bot, uid):
    """من غير كلمة الأمان: مهلة، عشان صاحب الخزنة يلحق يلغي لو مش هو."""
    await asyncio.to_thread(store.set_reset, uid, int(time.time() + T.RESET_HOURS * 3600))
    await save_backup(bot)
    await panel(bot, uid, T.RESET_WAIT.format(hours=T.RESET_HOURS), home_key([(T.B_RESET_CANCEL, 'r:cancel', RED)]))


def new_code(uid, context):
    code = f'{secrets.randbelow(10 ** 6):06}'
    reset_codes[uid] = (code, time.time() + 600, 0)
    context.user_data['wait'] = ('code',)
    return T.RESET_CODE.format(code=code), home_key([(T.B_RESET_CANCEL, 'r:cancel', RED)])


async def reset_code(message, context, typed):
    uid = message.from_user.id
    code, until, tries = reset_codes.get(uid, ('', 0, 0))
    row = await db(store.rescue, uid)
    good = code and time.time() < until and tries < 5 and row and vault.same(typed, code)
    if code:
        reset_codes[uid] = (code, until, tries + 1)
    key = vault.use_spare(uid, row[0]) if good else None
    if not key:
        await step(message, T.RESET_CODE_BAD, home_key([(T.B_RESET_CANCEL, 'r:cancel', RED)]))
        return
    reset_codes.pop(uid, None)
    await asyncio.to_thread(store.set_reset, uid, 0)
    context.user_data['wait'] = ('pin', None, key)
    await step(message, T.VAULT_PIN_NEW, home_key())


async def on_reset(update: Update, context: Context):
    query = update.callback_query
    uid, page = query.from_user.id, query.data[2:]
    row = await db(store.rescue, uid)
    await query.answer()
    if page == 'cancel':
        reset_codes.pop(uid, None)
        await asyncio.to_thread(store.set_reset, uid, 0)
        await save_backup(context.bot)
        context.user_data.pop('wait', None)
        await edit(query.message, T.RESET_STOPPED, home_key())
    elif page == 'late' and row and time.time() - context.user_data.pop('number_ok', 0) < 900:
        context.user_data.pop('wait', None)
        await reset_later(context.bot, uid)
    elif page == 'code' and row and 0 < row[2] <= time.time():
        await edit(query.message, *new_code(uid, context))
    else:
        await edit(query.message, T.RESET_CODE_BAD, home_key())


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


async def vault_screen(uid, note=''):
    count = len(await db(store.vault_files, uid, default=[]))
    rescue = await db(store.rescue, uid)
    return (f'{note}\n\n' if note else '') + T.VAULT.format(count=count), keyboard(
        [(T.B_V_SHOW, 'v:show:0', GREEN)],
        [(T.B_V_RESCUE_ON, 'v:unrescue', None) if rescue else (T.B_V_RESCUE_OFF, 'v:rescue')] if vault.SECRET else [],
        [(T.B_V_PIN, 'v:pin'), (T.B_V_DROP, 'v:drop', None)], [(T.B_V_LOCK, 'v:lock', RED)])


async def open_vault(bot, uid, key, note=''):
    await lock_vault(bot, uid)
    menu = await panel(bot, uid, *await vault_screen(uid, note))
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


async def clear_shown(bot, uid, session):
    ids, session['shown'] = session['shown'], []
    for start_at in range(0, len(ids), 100):
        try:
            await bot.delete_messages(uid, ids[start_at:start_at + 100])
        except TelegramError as error:
            log.warning("قفل الخزنة: %s", error)


async def lock_vault(bot, uid):
    """ينسى المفتاح، ويمسح اللي اتعرض، ومكان الخزنة ترجع القايمة العادية."""
    session = open_vaults.pop(uid, None)
    if session:
        await clear_shown(bot, uid, session)
        await edit(session['menu'], *await home_screen(uid))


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
        """التنبيه يظهر في رسالة الخزنة نفسها، بس تحت الملف."""
        session['menu'] = await panel(bot, uid, *await vault_screen(uid, text), fresh=True)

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
        if has_file(query.message):
            await remove(query.message)
        else:
            await edit(query.message, *await home_screen(uid))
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
            await clear_shown(bot, uid, session)          # الصفحة الجديدة مكان القديمة
            await edit(session['menu'], T.WORKING)
            for name, file_id, *_ in files[first:first + VAULT_PAGE]:
                if open_vaults.get(uid) is not session:
                    return
                async with slots:
                    await show_file(bot, uid, session, name, file_id)
            session['time'] = time.time()
            if open_vaults.get(uid) is session:
                last = min(first + VAULT_PAGE, len(files))
                turn = [(T.B_PREV, f'v:show:{first - VAULT_PAGE}', BLUE)] if first >= VAULT_PAGE else []
                if last < len(files):
                    turn.append((T.B_V_MORE, f'v:show:{last}', BLUE))
                session['menu'] = await panel(bot, uid, T.VAULT_PAGE_TEXT.format(first=first + 1, last=last, count=len(files)),
                                              keyboard(turn, [(T.B_BACK, 'v:home', None), (T.B_V_LOCK, 'v:lock', RED)]), fresh=True)
        except Exception as error:
            log.warning("عرض الخزنة: %s: %s", type(error).__name__, str(error)[:200])
            session['menu'] = await panel(bot, uid, *await vault_screen(uid, T.TOOL_FAILED), fresh=True)
        finally:
            busy.discard(uid)
        return
    await query.answer()
    if page == 'lock':
        context.user_data.pop('wait', None)
        await drop_ask(bot, uid, context)
        await lock_vault(bot, uid)
    elif page == 'home':
        context.user_data.pop('wait', None)
        await drop_ask(bot, uid, context)
        await clear_shown(bot, uid, session)
        await edit(session['menu'], *await vault_screen(uid))
    elif page == 'pin':
        context.user_data['wait'] = ('pin', None, session['key'])
        await edit(session['menu'], T.VAULT_PIN_NEW, keyboard([(T.B_BACK, 'v:home', None)]))
    elif page == 'rescue' and vault.SECRET:
        context.user_data['wait'] = ('rescue',)
        await edit(session['menu'], T.RESCUE_SHARE, keyboard([(T.B_BACK, 'v:home', None)]))
        await ask_number(bot, uid, context)
    elif page == 'unrescue':
        await asyncio.to_thread(store.drop_rescue, uid)
        await save_backup(bot)
        await edit(session['menu'], *await vault_screen(uid, T.RESCUE_REMOVED))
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
        else:
            await remove(query.message)
            if query.message.message_id in session['shown']:
                session['shown'].remove(query.message.message_id)


# ---------- الدعوات ----------
async def invites_on():
    return await db(store.get, 'invites', default='') == '1'


def price_of(number):
    """سعر الدعوة رقم كذا: كل شريحة أغلى من اللي قبلها بجنيه."""
    price = (number - 1) // T.INVITE_STEP + 1
    return min(price, T.INVITE_TOP) if T.INVITE_TOP else price


def earned(count):
    """كل دعوة بسعر شريحتها، والقديم سعره ما بيتغيرش."""
    full, rest = divmod(count, T.INVITE_STEP)
    return sum(T.INVITE_STEP * price_of(level * T.INVITE_STEP + 1) for level in range(full)) + rest * price_of(count or 1)


def balance(stats):
    """تمن الدعوات الجديدة بس، بسعر الشريحة اللي وصلها."""
    return earned(stats['good']) - earned(stats['used']) if stats else 0


def invite_level(good):
    """المستوى الحالي وشريط التقدم وجدول الأسعار."""
    done, now, later = good % T.INVITE_STEP, price_of(good + 1), price_of(good + T.INVITE_STEP + 1)
    full = done * 10 // T.INVITE_STEP
    shown = T.INVITE_TOP or 3
    lines = [T.INVITE_LINE.format(first=n * T.INVITE_STEP + 1, last=(n + 1) * T.INVITE_STEP, price=n + 1)
             for n in range(shown - 1 if T.INVITE_TOP else shown)]
    lines.append(T.INVITE_LINE_TOP.format(first=(shown - 1) * T.INVITE_STEP + 1, price=shown) if T.INVITE_TOP
                 else T.INVITE_LINE_MORE.format(step=T.INVITE_STEP))
    return {'level': now, 'price': now, 'prices': '\n'.join(lines),
            'bar': '▰' * full + '▱' * (10 - full) + f'  {done}/{T.INVITE_STEP}' if later > now else '▰' * 10,
            'next': T.INVITE_NEXT.format(left=T.INVITE_STEP - done, price=later) if later > now else T.INVITE_TOPPED}


async def invite_screen(uid):
    stats = await db(store.invite_stats, uid)
    if not stats or not await invites_on():
        return T.INVITE_OFF, home_key()
    link = bot_link(uid)
    waiting = T.INVITE_WAITING.format(amount=stats['waiting']) if stats['waiting'] else ''
    return T.INVITE.format(**{**stats, 'waiting': waiting}, **invite_level(stats['good']), min=T.INVITE_MIN, link=link,
                           balance=balance(stats)), home_key([(T.B_INVITE_SHARE, 'go:sendref', GREEN)], [(T.B_INVITE_CASH, 'i:cash', BLUE)])


async def on_invite(update: Update, context: Context):
    query = update.callback_query
    uid, bot = query.from_user.id, context.bot
    _, page, *rest = query.data.split(':')
    if page == 'cash':
        stats = await db(store.invite_stats, uid)
        amount = balance(stats)
        if not stats or not await invites_on():
            await query.answer(T.INVITE_OFF, show_alert=True)
        elif stats['waiting']:
            await query.answer(T.INVITE_PENDING, show_alert=True)
        elif stats['new'] < T.INVITE_MIN:
            await query.answer(T.INVITE_FEW.format(min=T.INVITE_MIN, new=stats['new'], left=T.INVITE_MIN - stats['new']),
                               show_alert=True)
        else:
            await query.answer()
            context.user_data.pop('wait', None)
            context.user_data.pop('cash', None)
            await edit(query.message, *pay_choose(amount))
        return
    if page == 'way':
        await query.answer()
        ready = await cash_ready(uid)
        if not ready or rest[0] not in T.PAY_WAYS:
            await edit(query.message, *await invite_screen(uid))
            return
        context.user_data['wait'] = ('wallet', rest[0])
        await edit(query.message, *pay_ask(rest[0], ready[1]))
        return
    if page == 'send':
        await query.answer()
        await send_cash(query, context)
        return
    await query.answer()
    if not OWNER or uid != OWNER or page not in ('paid', 'no'):
        return
    row = await asyncio.to_thread(store.end_payout, rest[0], 'paid' if page == 'paid' else 'no')
    try:
        await query.message.edit_reply_markup(None)
    except TelegramError:
        pass
    if not row:
        return
    await save_backup(bot)
    await query.message.reply_text((T.INVITE_CLOSED_PAID if page == 'paid' else T.INVITE_CLOSED_NO).format(amount=row[1]))
    try:
        await bot.send_message(row[0], (T.INVITE_PAID if page == 'paid' else T.INVITE_REFUSED).format(amount=row[1]))
    except TelegramError as error:
        log.warning("إشعار السحب: %s", error)


async def cash_ready(uid):
    """(البيانات, المبلغ) لو مسموحله يسحب دلوقتي، وإلا None."""
    stats = await db(store.invite_stats, uid)
    if not OWNER or not stats or not await invites_on() or stats['waiting'] or stats['new'] < T.INVITE_MIN:
        return None
    return stats, balance(stats)


def pay_choose(amount):
    ways = [(name, f'i:way:{key}', style) for key, (name, style) in T.PAY_WAYS.items()]
    return T.PAY_CHOOSE.format(amount=amount), keyboard(ways[:1], ways[1:3], ways[3:], [(T.B_BACK, 'go:invite', None)])


def pay_ask(way, amount, problem=''):
    text = (T.PAY_INSTA if way == 'insta' else T.PAY_NUMBER).format(way=T.PAY_WAYS[way][0], amount=amount)
    return text + problem, keyboard([(T.B_BACK, 'i:cash', None)])


def read_account(way, text):
    """(الرقم أو العنوان, الاسم, المشكلة لو فيه)."""
    text = ' '.join(re.sub(r'[\u200e\u200f\u202a-\u202e]', '', text).translate(
        str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789')).split())[:150]
    found = re.search(r'(?<![\d+])(?:\+?20|0)1[0125](?:[ -]?\d){8}(?!\d)', text)
    if not found and way == 'insta':
        found = re.search(r'[A-Za-z0-9._-]{2,50}@instapay\b', text, re.I)
    if not found:
        return '', '', T.PAY_BAD_INSTA if way == 'insta' else T.PAY_BAD
    number = found[0]
    if '@' not in number:
        number = '0' + re.sub(r'\D', '', number)[-10:]
    name = (text[:found.start()] + ' ' + text[found.end():]).strip(' -:،,')
    return number, ' '.join(name.split())[:60], '' if len(re.findall(r'[^\W\d_]', name)) > 1 else T.PAY_NO_NAME


async def read_wallet(message, context, way):
    """كتب بيانات الاستلام: نراجعها معاه قبل ما الطلب يتبعت."""
    ready = await cash_ready(message.from_user.id)
    if not ready:
        context.user_data.pop('wait', None)
        await step(message, *await invite_screen(message.from_user.id))
        return
    number, name, problem = read_account(way, message.text)
    if problem:
        await step(message, *pay_ask(way, ready[1], problem))
        return
    context.user_data.pop('wait', None)
    context.user_data['cash'] = (way, number, name)
    await step(message, T.PAY_CONFIRM.format(way=T.PAY_WAYS[way][0], number=html.escape(number), name=html.escape(name), amount=ready[1]),
               keyboard([(T.B_PAY_SEND, 'i:send', GREEN)], [(T.B_PAY_EDIT, f'i:way:{way}', BLUE)], [(T.B_BACK, 'i:cash', None)]))


async def send_cash(query, context):
    """الطلب يوصل للمالك، والتحويل بيعمله بنفسه."""
    user, bot, message = query.from_user, context.bot, query.message
    account = context.user_data.pop('cash', None)      # قبل أي انتظار، عشان الدوسة التانية ما تبعتش طلبين
    ready = await cash_ready(user.id)
    if not account or not ready:
        await edit(message, *await invite_screen(user.id))
        return
    (way, number, holder), (stats, amount) = account, ready
    name = secrets.token_hex(6)
    await asyncio.to_thread(store.ask_payout, name, user.id, amount, stats['new'])
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(T.B_PAY_COPY, copy_text=CopyTextButton(number))],
        [button(T.B_PAID, f'i:paid:{name}', GREEN), button(T.B_REFUSE, f'i:no:{name}', RED)]])
    try:
        await bot.send_message(OWNER, T.INVITE_REQUEST.format(
            **stats, amount=amount, name=html.escape(user.full_name), username=f'@{user.username}' if user.username else '',
            id=user.id, way=T.PAY_WAYS[way][0], number=html.escape(number), holder=html.escape(holder)), reply_markup=markup)
    except TelegramError as error:
        log.warning("طلب السحب: %s", error)
        await asyncio.to_thread(store.end_payout, name, 'no')
        await edit(message, T.TOOL_FAILED, home_key())
        return
    await save_backup(bot)
    await edit(message, T.INVITE_ASKED.format(amount=amount), home_key())


# ---------- التنقل ----------
async def on_go(update: Update, context: Context):
    query = update.callback_query
    uid, page, message = query.from_user.id, query.data[3:], query.message
    back = keyboard([(T.B_BACK, 'go:home')])
    if not getattr(message, 'text', None) and page not in ('mute', 'joined'):      # زرار تحت نتيجة (ستيكر أو ملف): النتيجة تفضل، واللوحة تفتح تحتها
        message = await panel(context.bot, uid, T.WORKING, fresh=True)
    if page == 'joined':
        if await must_join(context.bot, uid, fresh=True):
            await query.answer(T.JOIN_NOT_YET, show_alert=True)
            return
        await query.answer()
        if context.user_data.pop('from_pm', None) and OWNER and uid != OWNER:
            await back_to_chat(context.bot, uid)
            return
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
    await drop_ask(context.bot, uid, context)
    if page == 'notify':
        await db(store.seen, uid)
        state = await db(store.state, uid, default=ON)
        await db(store.set_state, uid, ON if state == MUTED else MUTED)
    if page == 'home':
        await lock_vault(context.bot, uid)
    if page in ('home', 'notify'):
        context.user_data.pop('pdf', None)
        context.user_data.pop('merge', None)
        await edit(message, *await home_screen(uid))
    elif page == 'invite':
        await edit(message, *await invite_screen(uid))
    elif page == 'share':
        await edit(message, *share_screen(uid))
    elif page == 'channels':
        await edit(message, *await channels_screen(uid))
    elif page == 'email':
        await edit(message, *await emails_screen(uid))
    elif page == 'sendref':
        await edit(message, *(share_screen(uid, invite=True) if await invites_on() else await invite_screen(uid)))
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
            await panel(context.bot, uid, T.CONTACT_ASK, back, fresh=True)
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
        await edit(message, *await home_screen(uid))


async def on_old(update: Update, context: Context):
    await update.callback_query.answer(T.EXPIRED, show_alert=True)


# ---------- لوحة المالك ----------
# ---------- الخاص بتاع المالك (Chat Automation) ----------
waiting = {}      # رسالة الانضمام اللي لسه في الخاص: (التوصيلة, رقم الرسالة)
prompted = {}     # آخر مرة بعتنا لكل شخص رسالة "ادخل البوت الأول"
connections = {}  # رقم التوصيلة: None لو مش بتاعة المالك، وإلا هل مسموح بالمسح


async def personal(update: Update, context: Context):
    """اللي يراسل المالك في الخاص من غير ما يكون في البوت، بيجيله رد يدخل البوت.
    رسالته بتتنقل للمالك هنا الأول، وبعدها بتتمسح من الشات. الرسايل القديمة ما بنلمسهاش."""
    if update.business_connection:
        if OWNER and update.business_connection.user.id == OWNER:
            await connected(update.business_connection, context.bot)
        else:
            await user_connected(update.business_connection, context.bot)
        raise ApplicationHandlerStop
    if update.business_message:
        try:
            owner, *rights = await link_of(context.bot, update.business_message.business_connection_id)
            if owner == OWNER:
                await check_personal(update.business_message, context.bot)
            else:
                await guard_private(update.business_message, context.bot, owner, *rights)
        except Exception as error:
            log.warning("الخاص: %s: %s", type(error).__name__, str(error)[:200])
        raise ApplicationHandlerStop
    query = update.callback_query
    if query and query.data == 'q:pm':
        try:
            await check_private(query, context.bot)
        except TelegramError as error:
            log.warning("حماية الخاص: %s", error)
        raise ApplicationHandlerStop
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
    return keyboard([(T.B_PM_JOIN, f'https://t.me/{bot.username}?start=pm', GREEN)])


async def back_to_chat(bot, uid):
    """خلص الانضمام: زرار يرجّعه للشات، ورسالة تفعيل توصله هناك فتطلعله كإشعار."""
    try:
        owner = (await bot.get_chat(OWNER)).username
    except TelegramError:
        owner = None
    await panel(bot, uid, T.PM_BACK, home_key([(T.B_PM_BACK, f'https://t.me/{owner}', GREEN)] if owner else []), fresh=True)
    link, old = waiting.pop(uid, (None, None))
    if not link or connections.get(link, True) is None:
        return
    try:
        await bot.send_message(uid, T.PM_OK, business_connection_id=link)
        await bot.delete_business_messages(link, [old])      # رسالة "انضم" خلاص مالهاش لازمة
    except TelegramError as error:
        log.warning("الرجوع للشات: %s", error)


async def check_visitor(query, bot):
    """زرار التحقق في الرسايل القديمة اللي اتبعتت قبل ما نشيله."""
    message = query.message
    if query.from_user.id == OWNER or connections.get(message.business_connection_id, True) is None:
        await query.answer()
    elif not await in_bot(query.from_user.id):
        await query.answer(T.PM_NOT_YET, show_alert=True)
    else:
        await query.answer()
        waiting.pop(query.from_user.id, None)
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
        sent = await bot.send_message(message.chat.id, T.PM_JOIN, business_connection_id=link, reply_markup=visitor_keys(bot))
        if len(waiting) > 5000:
            waiting.clear()
        waiting[user.id] = (link, sent.message_id)


async def relay(bot, message):
    """يحفظ الرسالة في خانة رسائل المستخدمين من غير إشعار. True لما تتحفظ فعلًا، وساعتها بس تتمسح من الشات."""
    user, kind, file_id = message.from_user, 'text' if message.text else '', ''
    for name in ('photo', 'animation', 'video', 'voice', 'audio', 'document', 'sticker', 'video_note'):
        item = getattr(message, name)
        if item and not kind:
            kind, file_id = name, (item[-1] if name == 'photo' else item).file_id
    if not kind:
        return False
    await asyncio.to_thread(store.add_mail, secrets.token_hex(6), user.id, user.full_name[:80], user.username or '',
                            kind, message.text or message.caption or '', file_id)
    return await save_backup(bot)


PAGE = 8
known = {}      # آخر بيانات اتسجلت لكل مستخدم، عشان ما نكتبش في القاعدة مع كل ضغطة


async def track(update: Update, context: Context):
    user, chat, change = update.effective_user, update.effective_chat, update.my_chat_member
    if change and chat.type == 'channel':
        await channel_change(context.bot, change)
        return
    if change and chat.type in ('group', 'supergroup'):
        await group_change(context.bot, change)
        return
    if change and chat.type == 'private' and change.new_chat_member.status == 'kicked':   # قفل البوت
        known.pop(user.id, None)
        await db(store.set_state, user.id, BLOCKED)
        return
    query = update.callback_query
    if not (update.message or query):
        return
    if query and chat.type == 'private' and query.message and query.message.text and not (query.data or '').startswith(
            ('go:mute', 'go:contact_new', 'o:reply', 'v:del', 'i:paid', 'i:no', 'o:hide', 'e:open', 'o:refund')):
        old = panels.get(user.id)
        panels[user.id] = query.message
        if old and old.message_id != query.message.message_id:
            await remove(old)
    if not user or user.is_bot or not chat or chat.type != 'private':
        return
    started = re.fullmatch(r'/start ref_(\d{1,16})', (update.message.text or '') if update.message else '')
    if started and user.id != OWNER and await invites_on():      # قبل التسجيل، عشان نعرف إنه جديد فعلًا
        await db(store.invite, user.id, int(started[1]))
    visit = re.fullmatch(r'/start ch_(\d{1,16})', (update.message.text or '') if update.message else '')
    if visit and user.id != OWNER:
        await db(store.visit, user.id, int(visit[1]))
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
    mails, new_mails = await db(store.mail_count, default=(0, 0))
    force = await force_on()
    warning = '' if store.permanent or saved['ready'] else T.ADMIN_NO_DB
    if force and not await can_check(bot):
        warning += T.ADMIN_NOT_IN_CHANNEL.format(channel=T.CHANNEL)
    personal_on = await db(store.get, 'pm', '1', default='') == '1' and await db(store.get, 'pm_link', default='')
    if box.READY and mail_state['error']:
        warning += T.ADMIN_MAIL_ERROR.format(error=html.escape(mail_state['error']))
    channels = (await db(store.all_channels, 0, 1, default=(0, 0, [])))[0]
    people, paid, asked = await db(store.invite_totals, default=([], 0, 0))
    good = sum(used + new for used, new in people)
    if good or paid:
        warning = T.ADMIN_INVITES.format(good=good, paid=paid, owed=asked + sum(earned(used + new) - earned(used) for used, new in people)) + warning
    return T.ADMIN.format(warning=warning, **numbers), keyboard(
        [(T.B_USERS.format(count=numbers['users']), 'o:count', BLUE)],
        [((T.B_INBOX_NEW if new_mails else T.B_INBOX).format(count=mails, new=new_mails), 'o:inbox:0', GREEN if new_mails else BLUE)],
        [(T.B_ALL_CHANNELS.format(count=channels), 'o:channels:0', BLUE)] if channels else [],
        [(T.B_SUBS.format(count=(await db(store.all_packs, int(time.time()), 0, 1, default=(0, 0, [])))[0]), 'o:subs:0', BLUE)] if box.READY else [],
        [(T.B_ADMIN_MAILBOX, 'o:mailbox', BLUE if box.READY else GREEN)],
        [(T.B_SEND, 'o:send', GREEN), (T.B_REFRESH, 'o:home', BLUE)],
        [(T.B_INV_ON, 'o:invites', GREEN) if await invites_on() else (T.B_INV_OFF, 'o:invites', RED)],
        [(T.B_FORCE_ON, 'o:force', GREEN) if force else (T.B_FORCE_OFF, 'o:force', RED)],
        [(T.B_PM_ON, 'o:pm', GREEN) if personal_on else (T.B_PM_OFF, 'o:pm', RED)],
        [(T.B_DEL_ON, 'o:pmdel', GREEN) if await db(store.get, 'pm_delete', '1', default='') == '1' else
         (T.B_DEL_OFF, 'o:pmdel', RED)] if personal_on else [],
        [(T.K_HOME, 'go:home', GREEN)])


MAILS_PAGE, MAIL_SHORT = 6, 400


def turn_keys(page, count, size, link):
    pages = max(1, -(-count // size))
    return ([(T.B_PREV, link.format(page - 1), None)] if page else []) + (
        [(f'{page + 1} / {pages}', link.format(page), None)] if pages > 1 else []) + (
        [(T.B_NEXT, link.format(page + 1), None)] if page + 1 < pages else [])


def chat_key(uid, username):
    """يفتح الشات الخاص. اللي مالوش يوزر بيتفتح من شاشة لوحده، عشان تليجرام ممكن يرفض الزرار."""
    return T.B_PM_OPEN, f'https://t.me/{username}' if username else f'o:chat:{uid}', BLUE


async def inbox_screen(page=0):
    """أسامي اللي بعتوا بس، والرسايل ما تظهرش غير لما يدوس على الاسم."""
    count, new = await db(store.mail_count, default=(0, 0))
    people, start, rows = await db(store.mail_people, max(0, page) * PAGE, PAGE, default=(0, 0, []))
    keys = [[((T.INBOX_PERSON_NEW if fresh else T.INBOX_PERSON).format(name=(name or T.NO_NAME)[:30], count=total, new=fresh),
              f'o:mail:{uid}:0', GREEN if fresh else None), chat_key(uid, username)] for uid, name, username, total, fresh, _ in rows]
    text = T.INBOX.format(count=count, new=new) if rows else T.INBOX_NONE
    return text, keyboard(*keys, turn_keys(start // PAGE, people, PAGE, 'o:inbox:{}'),
                          [(T.B_MAIL_CLEAR, 'o:clear', RED)] if rows else [], [(T.B_BACK, 'o:home')])


async def mail_screen(uid, page=0):
    count, start, rows = await db(store.mails, uid, max(0, page) * MAILS_PAGE, MAILS_PAGE, default=(0, 0, []))
    if not rows:
        return await inbox_screen()
    lines, keys = [], []
    for number, (key, _, _, kind, body, added, seen) in enumerate(rows, start + 1):
        label_ = T.MAIL_KINDS[kind]
        short = html.escape(body[:MAIL_SHORT]) + ('…' if len(body) > MAIL_SHORT else '')
        if kind != 'text':
            short = f'{label_}\n{short}' if short else label_
        lines.append(T.MAIL_LINE.format(number=number, mark='' if seen else '🔴 ', body=short,
                                        when=f'{last_seen(added[:10])}  {added[11:16]}'))
        if kind != 'text' or len(body) > MAIL_SHORT:
            keys.append((f'{number}. {label_}', f'o:open:{key}', BLUE))
    await db(store.read_mails, [row[0] for row in rows if not row[6]])
    name, username = rows[0][1], rows[0][2]
    person = await db(store.person, uid)
    reply = [(T.B_REPLY, f'o:reply:{uid}', GREEN)] if person and person['state'] != BLOCKED else []
    text = T.MAILS.format(name=html.escape(name or T.NO_NAME), id=uid, count=count, lines='\n'.join(lines),
                          username=f'@{html.escape(username)}' if username else T.NO_USERNAME)
    return text, keyboard(*[keys[n:n + 2] for n in range(0, len(keys), 2)],
                          turn_keys(start // MAILS_PAGE, count, MAILS_PAGE, f'o:mail:{uid}:{{}}'), reply,
                          [chat_key(uid, username),
                           (T.B_MAIL_DROP, f'o:drop:{uid}', RED)], [(T.B_BACK, 'o:inbox:0', None)])


async def open_mail(query, bot, key):
    """الصورة أو الصوت أو الرسالة الطويلة، في رسالة لوحدها ومعاها زرار إخفاء."""
    row = await db(store.mail, key)
    hide = keyboard([(T.B_MAIL_HIDE, 'o:hide', RED)])
    try:
        if not row:
            raise BadRequest('missing')
        kind, body, file_id = row
        if kind == 'text':
            await bot.send_message(OWNER, body, parse_mode=None, reply_markup=hide)
        else:
            extra = {} if kind in ('sticker', 'video_note') else {'caption': html.escape(body[:1000]) or None}
            await getattr(bot, f'send_{kind}')(OWNER, file_id, reply_markup=hide, **extra)
        await query.answer()
    except TelegramError as error:
        log.warning("فتح رسالة: %s", error)
        await query.answer(T.MAIL_GONE, show_alert=True)


async def crowd_screen():
    """الأرقام بس، والأسامي بزرار لوحدها."""
    numbers = await db(store.crowd, default=dict.fromkeys(('users', 'new', 'new_week', 'active', 'active_week', 'gone'), 0))
    return T.CROWD.format(**numbers), keyboard(
        [(T.B_SHOW_USERS, 'o:users:0', GREEN)], [(T.B_GONE.format(count=numbers['gone']), 'o:users:0:gone', RED)],
        [(T.B_FIND, 'o:find', BLUE)], [(T.B_BACK, 'o:home')])


def last_seen(day):
    try:
        days = (date.fromisoformat(today()) - date.fromisoformat(day)).days
    except ValueError:
        return day
    return T.DAY_TODAY if days < 1 else T.DAY_YESTERDAY if days == 1 else T.DAY_AGO.format(days=days)


def people_cards(rows, start, back):
    """كارت لكل مستخدم، وزراير بأرقامهم."""
    lines, keys = [], []
    for number, (uid, name, username, day, total, state, gone) in enumerate(rows, start + 1):
        lines.append((T.USERS_LINE_GONE if state == BLOCKED else T.USERS_LINE).format(
            when=f'{last_seen(gone[:10])}  {gone[11:]}' if gone else T.GONE_UNKNOWN, number=number, mark='🟢' if state == ON and day == today() else T.USERS_MARKS[state],
            name=html.escape((name or T.NO_NAME)[:40]), username=f'@{html.escape(username)}' if username else T.NO_USERNAME,
            total=total, last=last_seen(day)))
        keys.append((str(number), f'o:user:{uid}:{back}', BLUE))
    return '\n'.join(lines), [keys[n:n + 4] for n in range(0, len(keys), 4)]


async def users_screen(page=0, kind='all'):
    kind = kind if kind in T.USERS_KINDS else 'all'
    count, start, rows = await db(store.people, kind, max(0, page) * PAGE, PAGE, default=(0, 0, []))
    page, pages = start // PAGE, max(1, -(-count // PAGE))
    lines, keys = people_cards(rows, start, f'{page}:{kind}')
    turn = [(T.B_PREV, f'o:users:{page - 1}:{kind}', None)] if page else []
    if pages > 1:
        turn.append((f'{page + 1} / {pages}', f'o:users:{page}:{kind}', None))
    if page + 1 < pages:
        turn.append((T.B_NEXT, f'o:users:{page + 1}:{kind}', None))
    tabs = [(name, f'o:users:0:{key}', GREEN if key == kind else None) for key, name in T.USERS_KINDS.items()]
    title = T.USERS_KINDS[kind]
    text = T.USERS.format(title=title, count=count, lines=lines) if rows else T.USERS_NONE.format(title=title)
    return text, keyboard(*keys, turn, tabs[:1] + tabs[3:4], tabs[1:3], tabs[4:] + [(T.B_FIND, 'o:find', BLUE)],
                          [(T.B_BACK, 'o:count', None)])


async def find_screen(text):
    rows = await db(store.find, text, PAGE, default=[])
    if not rows:
        return T.FIND_NONE, keyboard([(T.B_BACK, 'o:count', None)])
    lines, keys = people_cards(rows, 0, '0:all')
    return T.USERS.format(title=T.FIND_TITLE, count=len(rows), lines=lines), keyboard(
        *keys, [(T.B_FIND, 'o:find', BLUE)], [(T.B_BACK, 'o:count', None)])


async def user_screen(uid, back='0:all'):
    back = f'o:users:{back}'
    person = await db(store.person, uid)
    if not person:
        return T.ONE_MISSING, keyboard([(T.B_BACK, back)])
    text = T.USER_CARD.format(**{
        **person, 'name': html.escape(person['name'] or T.NO_NAME), 'state': T.USER_STATES[person['state']],
        'username': f"@{html.escape(person['username'])}" if person['username'] else T.NO_USERNAME})
    can = person['state'] == ON and person['id'] != OWNER
    chat = [(T.B_PM_OPEN, f"https://t.me/{person['username']}", BLUE)] if person['username'] and person['id'] != OWNER else []
    plan = [(T.B_PLAN_GIVE, f'o:give:{uid}', GREEN)] if box.READY and uid != OWNER else []
    return text, keyboard([(T.B_MESSAGE_USER, f'o:one:{uid}')] if can else [], chat, plan, [(T.B_BACK, back)])


async def owner_key(message, context, uid):
    """زراير اللوحة القديمة اللي ممكن تكون لسه ظاهرة: بتشتغل مرة وبتختفي."""
    text = message.text.strip()
    old = {'إرسال رسالة': T.K_SEND, 'عدد المستخدمين': T.K_USERS, 'لوحة التحكم': T.K_PANEL, '📢 إرسال للجميع': T.K_SEND, '📊 عدد المستخدمين': T.K_USERS, '⬇️ تحميل فيديو (عادي)': 'home',
           '⬇ تحميل فيديو (عادي)': 'home'}
    key = 'home' if text == T.K_HOME else old.get(text, text if text in (T.K_SEND, T.K_USERS, T.K_PANEL, T.K_INBOX) else None)
    if not key:
        return False
    if OWNER and uid == OWNER:
        context.user_data.pop('wait', None)
        greeted.discard(OWNER)
        await hide_keys(context.bot)
        await remove(message)
        if key == T.K_SEND:
            screen = send_screen()
        elif key == T.K_USERS:
            screen = await crowd_screen()
        elif key == T.K_INBOX:
            screen = await inbox_screen()
        else:
            screen = await (home_screen(uid) if key == 'home' else admin_screen(context.bot))
        await lock_vault(context.bot, uid)
        await panel(context.bot, uid, *screen, fresh=True)
        return True
    if text not in old:
        return False
    # مش المالك: نشيل الزراير القديمة من عنده
    note = T.OWNER_MISSING.format(id=uid) if not OWNER and key != 'home' else T.HOME
    await message.reply_text(note, reply_markup=ReplyKeyboardRemove())
    return True


def send_screen():
    return T.SEND_WHO, keyboard([(T.B_TO_ALL, 'o:all'), (T.B_TO_ONE, 'o:who')], [(T.B_BACK, 'o:home')])


async def admin(update: Update, context: Context):
    if not OWNER:
        await update.message.reply_text(T.OWNER_MISSING.format(id=update.effective_user.id))
    elif update.effective_user.id == OWNER:
        context.user_data.pop('wait', None)
        await hide_keys(context.bot)
        await panel(context.bot, OWNER, *await admin_screen(context.bot), fresh=True)


async def receivers():
    return [p for p in await db(store.audience, default=[]) if p != OWNER]


async def confirm_send(message, context, target):
    """target: رقم مستخدم واحد، أو None للكل."""
    context.user_data.pop('wait', None)
    if target is None:
        people = await receivers()
        if not people:
            await panel(context.bot, OWNER, T.SEND_NOBODY, keyboard([(T.B_BACK, 'o:home')]), fresh=True)
            return
        name = T.TARGET_ALL.format(count=len(people))
    else:
        person = await db(store.person, target)
        if not person or person['state'] != ON:
            await panel(context.bot, OWNER, T.ONE_OFF, keyboard([(T.B_BACK, 'o:home')]), fresh=True)
            return
        name = label(person)
    context.user_data['send'] = (message.message_id, target)
    await panel(context.bot, OWNER, T.SEND_CONFIRM.format(target=name), keyboard(
        [(T.B_SEND_NOW, f'o:go:{message.message_id}'), (T.B_CANCEL, 'o:home', RED)]), fresh=True)


async def on_admin(update: Update, context: Context):
    query = update.callback_query
    if not OWNER or query.from_user.id != OWNER:
        await query.answer()
        return
    page, _, value = query.data[2:].partition(':')
    message = query.message
    if page == 'open':
        await open_mail(query, context.bot, value)
        return
    if page == 'hide':
        await query.answer()
        await remove(message)
        return
    if page == 'pm':
        if not await db(store.get, 'pm_link', default=''):
            await query.answer()
            await edit(message, T.PM_HOW.format(bot=context.bot.username), keyboard([(T.B_BACK, 'o:home')]))
            return
        await db(store.put, 'pm', '' if await db(store.get, 'pm', '1', default='') == '1' else '1')
    if page == 'invites':
        await db(store.put, 'invites', '' if await invites_on() else '1')
    if page == 'pmdel':
        await db(store.put, 'pm_delete', '' if await db(store.get, 'pm_delete', '1', default='') == '1' else '1')
    if page == 'force':
        turn_on = not await force_on()
        await db(store.put, 'force', '1' if turn_on else '')
    await query.answer()
    if page == 'go':
        message_id, target = context.user_data.pop('send', (None, None))   # قبل الإرسال، عشان الدوسة التانية ما تبعتش مرتين
        if str(message_id) != value:
            await edit(message, *await admin_screen(context.bot))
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
        await panel(context.bot, OWNER, T.REPLY_ASK.format(name=label(person)), home_key(), fresh=True)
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
        number, _, kind = value.partition(':')
        await edit(message, *await users_screen(int(number), kind))
    elif page == 'user':
        target, _, back = value.partition(':')
        await edit(message, *await user_screen(int(target), back or '0:all'))
    elif page == 'inbox':
        await edit(message, *await inbox_screen(int(value)))
    elif page == 'mail':
        target, _, number = value.partition(':')
        await edit(message, *await mail_screen(int(target), int(number or 0)))
    elif page == 'drop':
        rows = (await db(store.mails, int(value), 0, 1, default=(0, 0, [])))[2]
        name = html.escape(rows[0][1] or T.NO_NAME) if rows else T.NO_NAME
        await edit(message, T.MAIL_DROP_ASK.format(name=name), keyboard(
            [(T.B_MAIL_DROP_YES, f'o:dropyes:{value}', RED)], [(T.B_BACK, f'o:mail:{value}:0', None)]))
    elif page == 'chat':
        person = await db(store.person, value) or {'id': int(value), 'name': '', 'username': ''}
        back = [(T.B_REPLY, f'o:reply:{value}', GREEN)], [(T.B_BACK, f'o:mail:{value}:0', None)]
        if not await edit(message, T.CHAT_OPEN.format(name=label(person)),
                          keyboard([(T.B_PM_OPEN, f'tg://user?id={value}', BLUE)], *back)):
            await edit(message, T.CHAT_CLOSED.format(name=label(person)), keyboard(*back))
    elif page == 'clear':
        count, last = await db(store.mail_last, default=(0, ''))
        if not count:
            await edit(message, *await inbox_screen())
            return
        await edit(message, T.MAIL_CLEAR_ASK.format(count=count), keyboard(
            [(T.B_MAIL_CLEAR_YES, f'o:clearyes:{last}', RED)], [(T.B_BACK, 'o:inbox:0', None)]))
    elif page == 'clearyes':
        await db(store.clear_mails, value)        # اللي وصل بعد سؤال التأكيد بيفضل
        await edit(message, *await inbox_screen())
    elif page == 'dropyes':
        await db(store.drop_mails, int(value))
        await edit(message, *await inbox_screen())
    elif page in ('refund', 'refundyes'):
        await refund(message, context.bot, page, value)
    elif page in ('give', 'giveask', 'giveyes', 'pack', 'stop', 'stopyes', 'subs'):
        await on_plan_admin(message, context.bot, page, value)
    elif page == 'mailbox':
        await edit(message, *mailbox_screen())
    elif page == 'mailset':
        context.user_data['wait'] = ('mailuser',)
        await edit(message, T.MAILBOX_ASK, keyboard([(T.B_BACK, 'o:mailbox', None)]))
    elif page == 'channels':
        await edit(message, *await all_channels_screen(int(value or 0)))
    elif page == 'chdrop':
        row = await db(store.channel, int(value))
        await edit(message, *(channel_ask(row[2], f'o:chyes:{value}', 'o:channels:0') if row else await all_channels_screen()))
    elif page == 'chyes':
        row = await db(store.channel, int(value))
        if row:
            await db(store.drop_channel, row[0])
            await leave(context.bot, row[0])
            await tell(context.bot, row[1], T.CHANNEL_REMOVED.format(title=html.escape(row[2])))
        await edit(message, *await all_channels_screen())
    elif page == 'count':
        await edit(message, *await crowd_screen())
    elif page == 'find':
        context.user_data['wait'] = ('find',)
        await edit(message, T.FIND_ASK, keyboard([(T.B_BACK, 'o:count', None)]))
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
    await edit(status, T.SEND_DONE.format(sent=sent, gone=gone, failed=failed), keyboard([(T.B_BACK, 'o:home')]))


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


# ---------- قنوات المستخدمين ----------
ADMINS = ('administrator', 'creator')


async def tell(bot, uid, text, markup=None):
    """رسالة لمستخدم، ولو مش فاتح البوت عادي."""
    try:
        await bot.send_message(uid, text, reply_markup=markup)
    except TelegramError:
        pass


def channel_ask(title, yes, back):
    return T.CHANNEL_DROP_ASK.format(title=html.escape(title)), keyboard([(T.B_CHANNEL_DROP_YES, yes, RED)], [(T.B_BACK, back, None)])


async def channels_screen(uid):
    rows = await db(store.channels, uid, default=[])
    add = [(T.B_CHANNEL_ADD, f"https://t.me/{share['bot']}?startchannel&admin=invite_users", GREEN)] if len(rows) < T.MAX_CHANNELS else []
    if not rows:
        return T.CHANNELS_NONE, keyboard(add, [(T.B_CHANNEL_CHECK, 'go:channels', BLUE)], [(T.B_BACK, 'go:home')])
    link = f"https://t.me/{share['bot']}?start=ch_{uid}"
    names = '\n'.join(f'• <a href="{html.escape(address)}">{html.escape(title)}</a>' for _, title, address in rows)
    guard, groups = await db(store.guard, uid), await db(store.groups, uid, default=[])
    if uid == OWNER:          # الخاص بتاع المالك ليه زراره في لوحة التحكم
        private = []
    else:
        private = [(T.B_GUARD_HOW, 'c:how', GREEN) if not guard else (T.B_GUARD_ON, 'c:turn', GREEN) if guard[1] else (T.B_GUARD_OFF, 'c:turn', RED)]
    markup = keyboard(private, [(T.B_GROUP_ADD, f"https://t.me/{share['bot']}?startgroup&admin=delete_messages", GREEN)], add,
                      *[[(T.B_CHANNEL_DROP.format(title=title[:30]), f'c:drop:{chat}', RED)] for chat, title, _ in rows],
                      *[[(T.B_GROUP_DROP.format(title=title[:30]), f'c:gdrop:{chat}', RED)] for chat, title in groups[:10]],
                      [(T.B_CHANNEL_CHECK, 'go:channels', BLUE)], [(T.B_BACK, 'go:home')])
    return T.CHANNELS.format(names=names, link=link, count=await db(store.visitors, uid, default=0),
                             private=T.GUARD_NONE if not guard else T.GUARD_ON if guard[1] else T.GUARD_OFF,
                             groups=html.escape('، '.join(title for _, title in groups[:10])) or T.GROUPS_NONE), InlineKeyboardMarkup(
        [[copy_key(T.B_CHANNEL_COPY, link)], *markup.inline_keyboard])


async def channel_change(bot, change):
    """البوت بقى مشرف في قناة، أو اتشال منها. اللي ضافه هو صاحب الإضافة."""
    chat, uid, now = change.chat, change.from_user.id, change.new_chat_member
    title = html.escape(chat.title or '')
    if f'@{chat.username or ""}'.lower() == T.CHANNEL.lower():      # قناة البوت نفسه ليها زرارها في لوحة التحكم
        return
    saved_row = await db(store.channel, chat.id)
    if now.status != 'administrator':
        if saved_row:
            await db(store.drop_channel, chat.id)
            await tell(bot, saved_row[1], T.CHANNEL_LOST.format(title=title))
        return
    if saved_row:
        if saved_row[1] != uid:
            await tell(bot, uid, T.CHANNEL_OTHER.format(title=title))
        return
    if len(await db(store.channels, uid, default=[])) >= T.MAX_CHANNELS:
        await tell(bot, uid, T.CHANNEL_FULL.format(limit=T.MAX_CHANNELS))
        return
    try:
        if (await bot.get_chat_member(chat.id, uid)).status not in ADMINS:
            return
        link = f'https://t.me/{chat.username}' if chat.username else (await bot.create_chat_invite_link(chat.id, name='AR Box')).invite_link
    except TelegramError as error:
        log.warning("إضافة قناة: %s", error)
        await tell(bot, uid, T.CHANNEL_FAILED.format(title=title))
        return
    if await db(store.add_channel, chat.id, uid, (chat.title or '')[:80], link, default=False):
        await tell(bot, uid, T.CHANNEL_ADDED.format(title=title), home_key([(T.B_CHANNELS, 'go:channels', GREEN)]))
        await save_backup(bot)


async def leave(bot, chat):
    """لازم يخرج، عشان لو اتضاف تاني تليجرام يبلّغنا."""
    try:
        await bot.leave_chat(chat)
    except TelegramError as error:
        log.warning("الخروج: %s", error)


async def unsubscribed(bot, owner, uid, fresh=False):
    """قنوات صاحب الحماية اللي الشخص ده مش مشترك فيها."""
    return [(T.B_JOIN_NAMED.format(title=title[:40]), link) for chat, title, link in await db(store.channels, owner, default=[])
            if not await joined(bot, uid, chat, fresh)]


def guard_keys(missing, check):
    return keyboard(*[[(title, link, BLUE)] for title, link in missing], [(T.B_JOINED, check, GREEN)])


def asked_lately(key, seconds=30):
    if time.time() - guard_asked.get(key, 0) < seconds:
        return True
    if len(guard_asked) > 20000:
        guard_asked.clear()
    guard_asked[key] = time.time()
    return False


# ---------- حماية الجروبات ----------
guard_asked = {}       # آخر مرة طلبنا من الشخص يشترك
group_admins = {}      # (الجروب, الشخص): وقت آخر تأكيد إنه مشرف


async def group_change(bot, change):
    chat, uid, now = change.chat, change.from_user.id, change.new_chat_member
    title, row = html.escape(chat.title or ''), await db(store.group, chat.id)
    if now.status != 'administrator':
        if row:
            await db(store.drop_group, chat.id)
            if not chat.type == 'group' or now.status != 'left':      # الجروب اللي بيترقى بيتنقل، مش بيتقفل
                await tell(bot, row[0], T.GROUP_LOST.format(title=title))
        elif now.status == 'member':
            await tell(bot, uid, T.GROUP_RIGHTS.format(title=title))
        return
    if row and row[0] != uid:
        await tell(bot, uid, T.GROUP_OTHER.format(title=title))
        return
    try:
        if (await bot.get_chat_member(chat.id, uid)).status not in ADMINS:
            return
    except TelegramError as error:
        log.warning("إضافة جروب: %s", error)
        return
    if not now.can_delete_messages:
        await tell(bot, uid, T.GROUP_RIGHTS.format(title=title))
    if not row:
        await db(store.add_group, chat.id, uid, (chat.title or '')[:80])
        if now.can_delete_messages:
            await tell(bot, uid, T.GROUP_ADDED.format(title=title) + ('' if await db(store.channels, uid, default=[]) else T.GUARD_NO_CHANNEL),
                       home_key([(T.B_CHANNELS, 'go:channels', GREEN)]))
        await save_backup(bot)


async def is_group_admin(bot, chat, uid):
    if time.time() - group_admins.get((chat, uid), 0) < 300:
        return True
    try:
        if (await bot.get_chat_member(chat, uid)).status not in ADMINS:
            return False
    except TelegramError:
        return True        # مش عارفين، فما نمسحش
    if len(group_admins) > 5000:
        group_admins.clear()
    group_admins[chat, uid] = time.time()
    return True


async def drop_later(message, seconds):
    await asyncio.sleep(seconds)
    await remove(message)


async def guard_group(update: Update, context: Context):
    """في الجروبات المحمية: اللي مش مشترك رسالته تتمسح، ويتقاله يشترك."""
    chat, user, message, query, bot = update.effective_chat, update.effective_user, update.message, update.callback_query, context.bot
    if not chat or chat.type not in ('group', 'supergroup'):
        return
    if query and query.data == 'q:group':
        row = await db(store.group, chat.id)
        good = not row or not await unsubscribed(bot, row[0], user.id, fresh=True)
        await query.answer(T.GROUP_OK if good else T.JOIN_NOT_YET, show_alert=not good)
        raise ApplicationHandlerStop
    if message and message.migrate_to_chat_id:
        await db(store.move_group, chat.id, message.migrate_to_chat_id)
        return
    if not message or not user or user.is_bot or message.sender_chat or message.new_chat_members or message.left_chat_member:
        return
    row = await db(store.group, chat.id)
    if not row or user.id == row[0]:
        return
    missing = await unsubscribed(bot, row[0], user.id)
    if not missing or await is_group_admin(bot, chat.id, user.id):
        return
    try:
        await message.delete()
    except TelegramError as error:
        log.warning("حماية جروب: %s", error)
        raise ApplicationHandlerStop
    if not asked_lately((chat.id, user.id)):
        try:
            note = await bot.send_message(chat.id, T.GROUP_ASK.format(name=html.escape(user.first_name or '')), disable_notification=True,
                                          message_thread_id=message.message_thread_id if message.is_topic_message else None,
                                          reply_markup=guard_keys(missing, 'q:group'))
            task = asyncio.create_task(drop_later(note, 60))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        except TelegramError as error:
            log.warning("حماية جروب: %s", error)
    raise ApplicationHandlerStop


# ---------- حماية الخاص للمستخدمين ----------
user_links = {}      # رقم التوصيلة: (صاحبها, يقدر يرد, يقدر يمسح)


def read_link(link):
    rights = link.rights
    user_links[link.id] = (link.user.id, bool(link.is_enabled and rights and rights.can_reply),
                           bool(link.is_enabled and rights and (rights.can_delete_all_messages)))
    return user_links[link.id]


async def link_of(bot, link):
    if link not in user_links:
        if len(user_links) > 20000:
            user_links.clear()
        uid, _, _ = read_link(await bot.get_business_connection(link))
        if uid != OWNER:
            await db(store.set_guard, uid, link)
    return user_links[link]


async def user_connected(link, bot):
    uid, reply, delete = read_link(link)
    await db(store.seen, uid)
    await db(store.set_guard, uid, link.id if link.is_enabled else '')
    text = T.GUARD_LOST if not link.is_enabled else T.GUARD_LINKED if reply and delete else T.GUARD_RIGHTS
    if link.is_enabled and not await db(store.channels, uid, default=[]):
        text += T.GUARD_NO_CHANNEL
    await tell(bot, uid, text, home_key([(T.B_CHANNELS, 'go:channels', GREEN)]))
    await save_backup(bot)


async def guard_private(message, bot, owner, reply, delete):
    """رسالة في الخاص بتاع مستخدم موصّل البوت. محتواها ما بيتحفظش."""
    user = message.from_user
    if not user or message.sender_business_bot:
        return
    if user.id == owner:                 # هو اللي بيراسله، فمسموحله يرد من غير اشتراك
        if message.chat.id != owner:
            await db(store.add_friend, owner, message.chat.id)
        return
    guard = await db(store.guard, owner)
    if user.is_bot or not reply or not delete or not guard or not guard[1] or await db(store.is_friend, owner, user.id, default=True):
        return
    missing = await unsubscribed(bot, owner, user.id)
    if not missing:
        return
    await bot.delete_business_messages(message.business_connection_id, [message.message_id])
    if not asked_lately((owner, user.id)):
        await bot.send_message(message.chat.id, T.GUARD_ASK, business_connection_id=message.business_connection_id,
                               reply_markup=guard_keys(missing, 'q:pm'))


async def check_private(query, bot):
    """زرار «اشتركت» في شات خاص."""
    message = query.message
    owner = (await link_of(bot, message.business_connection_id))[0]
    if query.from_user.id == owner or await unsubscribed(bot, owner, query.from_user.id, fresh=True):
        await query.answer('' if query.from_user.id == owner else T.JOIN_NOT_YET, show_alert=query.from_user.id != owner)
        return
    await query.answer()
    await bot.edit_message_text(T.GUARD_OK, chat_id=message.chat.id, message_id=message.message_id,
                                business_connection_id=message.business_connection_id)


async def on_channel(update: Update, context: Context):
    query = update.callback_query
    uid = query.from_user.id
    await query.answer()
    page, _, value = query.data[2:].partition(':')
    if page == 'how':
        await edit(query.message, T.GUARD_HOW.format(bot=share['bot']), keyboard([(T.B_CHANNEL_CHECK, 'go:channels', BLUE)], [(T.B_BACK, 'go:channels', None)]))
        return
    if page == 'turn':
        await db(store.turn_guard, uid)
    if page in ('gdrop', 'gyes') and re.fullmatch(r'-?\d+', value):
        group = await db(store.group, int(value))
        if group and group[0] == uid and page == 'gdrop':
            await edit(query.message, T.GROUP_DROP_ASK.format(title=html.escape(group[1])), keyboard(
                [(T.B_CHANNEL_DROP_YES, f'c:gyes:{value}', RED)], [(T.B_BACK, 'go:channels', None)]))
            return
        if group and group[0] == uid:
            await db(store.drop_group, int(value))
            await leave(context.bot, int(value))
    row = await db(store.channel, int(value)) if re.fullmatch(r'-?\d+', value) else None
    if row and row[1] == uid and page == 'drop':
        await edit(query.message, *channel_ask(row[2], f'c:yes:{value}', 'go:channels'))
        return
    if row and row[1] == uid and page == 'yes':
        await db(store.drop_channel, row[0])
        await leave(context.bot, row[0])
    await edit(query.message, *await channels_screen(uid))


async def all_channels_screen(page=0):
    """للمالك: كل القنوات اللي المستخدمين ضافوها."""
    count, start, rows = await db(store.all_channels, max(0, page) * PAGE, PAGE, default=(0, 0, []))
    return T.ALL_CHANNELS.format(count=count), keyboard(
        *[[(title[:30] or '-', link, BLUE), ('🗑', f'o:chdrop:{chat}', RED)] for chat, _, title, link in rows],
        turn_keys(start // PAGE, count, PAGE, 'o:channels:{}'), [(T.B_BACK, 'o:home')])


# ---------- الإيميلات ----------
mail_state = {'error': '', 'version': 0}
LETTERS_PAGE = 6


def address_of(name):
    return f'{name}@{box.DOMAIN}'


def copy_key(text, value):
    return InlineKeyboardButton(text, copy_text=CopyTextButton(value), style=GREEN)


def mailbox_screen():
    if not box.READY:
        return T.EMAIL_SETUP, home_key([(T.B_MAILBOX, 'o:mailset', GREEN)])
    state = html.escape(mail_state['error']) if mail_state['error'] else T.MAILBOX_OK
    return T.MAILBOX_NOW.format(user=html.escape(box.USER), state=state), keyboard([(T.B_MAILBOX_CHANGE, 'o:mailset', BLUE)], [(T.B_BACK, 'o:home')])


async def read_mailbox(message, context, wait, text):
    """المالك بيوصّل الصندوق: الإيميل، وبعده الباسورد. الباسورد بيتمسح من الشات ومش بيتكتب في أي سجل."""
    back = keyboard([(T.B_BACK, 'o:mailbox', None)])
    if wait[0] == 'mailuser':
        user = text.strip().lower()
        if not re.fullmatch(r'[a-z0-9._+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+', user):
            await step(message, T.MAILBOX_BAD, back)
            return
        context.user_data['wait'] = ('mailpass', user)
        await step(message, T.MAILBOX_PASSWORD.format(user=user), back)
        return
    user, password = wait[1], text.strip()
    await step(message, T.MAILBOX_TRY)
    mailbox = box.Mailbox(user, password)
    try:
        await asyncio.to_thread(mailbox.connect)
    except box.imaplib.IMAP4.error:
        await panel(context.bot, OWNER, T.MAILBOX_WRONG.format(user=user), back)
        return
    except Exception as error:
        log.warning("توصيل الصندوق: %s", type(error).__name__)
        await panel(context.bot, OWNER, T.MAILBOX_DOWN, back)
        return
    await asyncio.to_thread(mailbox.close)
    context.user_data.pop('wait', None)
    await asyncio.to_thread(store.put, 'mailbox', vault.lock_text('mailbox', json.dumps([user, password])))
    if user != box.USER:
        await asyncio.to_thread(store.put, 'mail_marks', '{}')
    box.setup(user, password)
    mail_state.update(error='', version=mail_state['version'] + 1)
    await panel(context.bot, OWNER, T.MAILBOX_DONE.format(user=user, domain=box.DOMAIN), home_key([(T.B_EMAIL, 'go:email', GREEN)]))
    await save_backup(context.bot)


async def load_mailbox():
    locked = await db(store.get, 'mailbox', default='')
    found = vault.open_text('mailbox', locked) if locked else None
    if found:
        box.setup(*json.loads(found))


def price_list():
    return '\n'.join(T.PRICE_LINE.format(name=name, stars=price, dollars=dollars(price)) for name, _, price in T.PLANS.values())


def dollars(stars):
    return f'{stars / T.STARS_PER_DOLLAR:g}'


async def my_room(uid):
    """(المستخدم من المجاني, الباقات, اللي يقدر يعمله دلوقتي, وصل لحد اليوم)."""
    rows, packs = await db(store.boxes, uid, default=[]), await db(store.packs, uid, default=[])
    used, now = sum(1 for row in rows if not row[3]), time.time()
    alive = [p for p in packs if p[2] > now]
    room = max(0, T.MAX_BOXES - used) + sum(max(0, T.PLAN_BOXES - p[3]) for p in alive)
    today_left = max(0, T.MAX_BOXES + T.PLAN_BOXES * len(packs) - await db(store.boxes_today, uid, default=0))
    return used, packs, min(room, today_left), today_left < room


async def kind_screen(uid, back='go:email'):
    used, packs, _, _ = await my_room(uid)
    alive = [p for p in packs if p[2] > time.time()]
    mine = T.MY_SHORT.format(free=max(0, T.MAX_BOXES - used), all=T.MAX_BOXES, packs=T.MY_SHORT_PACKS.format(
        left=sum(max(0, T.PLAN_BOXES - p[3]) for p in alive), all=T.PLAN_BOXES * len(alive)) if alive else '')
    return T.EMAIL_KIND.format(mine=mine, boxes=T.PLAN_BOXES, prices=price_list()), keyboard(
        [(f'@{box.DOMAIN}', 'e:type', GREEN)], [(T.B_PLAN.format(boxes=T.PLAN_BOXES), 'e:plan', BLUE)],
        [(T.B_MY_PLAN, 'e:me', BLUE)], [(T.B_BACK, back, None)])


async def my_plan_screen(uid):
    """خطة المستخدم: المجاني وكل باقة، واللي فاضل في كل واحدة."""
    used, packs, left, capped = await my_room(uid)
    now = time.time()
    lines = [T.MY_FREE.format(used=used, all=T.MAX_BOXES, left=max(0, T.MAX_BOXES - used))]
    for number, (_, _, until, count) in enumerate(packs, 1):
        days = int((until - now) // 86400)
        lines.append(T.MY_PACK.format(number=number, used=count, all=T.PLAN_BOXES, left=max(0, T.PLAN_BOXES - count), until=day_of(until),
                                      days=T.DAYS_LEFT.format(days=days) if days else T.DAYS_LAST)
                     if until > now else T.MY_PACK_OVER.format(number=number, used=count, until=day_of(until)))
    return T.MY_PLAN.format(kind=T.MY_KINDS[any(p[2] > now for p in packs)], lines='\n\n'.join(lines), left=left,
                            note=T.MY_TODAY if capped else ''), keyboard(
        [(T.B_EMAIL_NEW, 'e:new', GREEN)] if left else [], [(T.B_PLAN.format(boxes=T.PLAN_BOXES), 'e:plan', BLUE)],
        *[[(T.B_PLAN_RENEW.format(number=number), f'e:again:{pack}', BLUE)] for number, (pack, *_) in enumerate(packs[:20], 1)],
        [(T.B_BACK, 'go:email', None)])


BOXES_PAGE = 10


async def emails_screen(uid, page=0):
    if not box.READY:
        return mailbox_screen() if uid == OWNER else (T.EMAIL_OFF, home_key())
    rows = await db(store.boxes, uid, default=[])
    if not rows:
        return await kind_screen(uid, 'go:home')
    packs, now = await db(store.packs, uid, default=[]), time.time()
    used = sum(1 for row in rows if not row[3])
    lines = [T.EMAILS_FREE.format(used=used, free='∞' if uid == OWNER else T.MAX_BOXES)] + [
        (T.PACK_LINE if until > now else T.PACK_LINE_OVER).format(number=number, used=count, boxes=T.PLAN_BOXES, until=day_of(until))
        for number, (_, _, until, count) in enumerate(packs, 1)]
    dead = {pack for pack, _, until, _ in packs if until <= now}
    start = max(0, min(page * BOXES_PAGE, (len(rows) - 1) // BOXES_PAGE * BOXES_PAGE))
    keys = [[(('⏸ ' if pack in dead else '🔴 ' if fresh else '') + f'{address_of(name)}  ({count})', f'e:box:{name}:0',
              None if pack in dead else GREEN if fresh else BLUE)] for name, count, fresh, pack in rows[start:start + BOXES_PAGE]]
    return T.EMAILS.format(packs='\n'.join(lines)), keyboard(
        *keys, turn_keys(start // BOXES_PAGE, len(rows), BOXES_PAGE, 'e:list:{}'),
        [(T.B_EMAIL_NEW, 'e:new', GREEN)] if await free_place(uid) is not None else [],
        [(T.B_MY_PLAN, 'e:me', BLUE)] if uid != OWNER else [],
        [(T.B_PLAN.format(boxes=T.PLAN_BOXES), 'e:plan', GREEN)] if uid != OWNER else [],
        *[[(T.B_PLAN_RENEW.format(number=number), f'e:again:{pack}', BLUE)] for number, (pack, *_) in enumerate(packs[:20], 1)],
        [(T.B_BACK, 'go:home')])


async def box_screen(uid, name, page=0):
    if await db(store.box_owner, name) != uid:
        return await emails_screen(uid)
    if await paused(name):
        pack = next((row[3] for row in await db(store.boxes, uid, default=[]) if row[0] == name), '')
        return T.EMAIL_PAUSED.format(address=address_of(name)), keyboard(
            [(T.B_PLAN_RENEW.format(number=await pack_number(uid, pack)), f'e:again:{pack}', GREEN)], [(T.B_EMAIL_DROP, f'e:drop:{name}', RED)], [(T.B_BACK, 'go:email', None)])
    count, start, rows = await db(store.letters, name, max(0, page) * LETTERS_PAGE, LETTERS_PAGE, default=(0, 0, []))
    keys = [[(('' if seen else '🔴 ') + (f'🔑 {code} · ' if code else '') + (subject or T.LETTER_NO_SUBJECT)[:40], f'e:read:{key}',
              None if seen else GREEN)] for key, _, subject, code, seen in rows]
    markup = keyboard(*keys, turn_keys(start // LETTERS_PAGE, count, LETTERS_PAGE, f'e:box:{name}:{{}}'),
                      [(T.B_EMAIL_REFRESH, f'e:box:{name}:0', BLUE), (T.B_EMAIL_DROP, f'e:drop:{name}', RED)], [(T.B_BACK, 'go:email', None)])
    text = (T.EMAIL_BOX if rows else T.EMAIL_EMPTY).format(address=address_of(name), count=count)
    return text, InlineKeyboardMarkup([[copy_key(T.B_EMAIL_COPY, address_of(name))], *markup.inline_keyboard])


def letter_screen(name, sender, subject, body, code, link, fresh=False):
    """fresh: رسالة واصلة دلوقتي، بتفضل ثابتة في الشات وزرارها بيفتح لوحة جديدة."""
    text = T.LETTER.format(subject=html.escape(subject or T.LETTER_NO_SUBJECT), sender=html.escape(sender), address=address_of(name),
                           code=T.LETTER_CODE.format(code=code) if code else '', body=html.escape(body or T.LETTER_EMPTY))
    rows = keyboard([(T.B_LINK_OPEN, link, BLUE)] if link else [], [(T.B_LETTER_BOX, f"e:{'open' if fresh else 'box'}:{name}:0", None)]).inline_keyboard
    return text, InlineKeyboardMarkup([*([[copy_key(T.B_CODE_COPY.format(code=code), code)]] if code else []), *rows])


async def make_email(message, context, text):
    """المستخدم كتب البريد. بيفضل مستني لو ما نفعش."""
    uid, name = message.from_user.id, box.clean_name(text)
    retry = keyboard([(T.B_BACK, 'go:email', None)])
    if not name:
        await step(message, T.EMAIL_BAD, retry)
        return
    if await email_full(uid):
        context.user_data.pop('wait', None)
        await step(message, *limit_screen())
        return
    if box.taken_by_us(name) or not await db(store.add_box, name, uid, await free_place(uid) or '', default=False):
        await step(message, T.EMAIL_TAKEN, retry)
        return
    context.user_data.pop('wait', None)
    await step(message, T.EMAIL_DONE.format(address=address_of(name)), InlineKeyboardMarkup([
        [copy_key(T.B_EMAIL_COPY, address_of(name))],
        *keyboard([(T.B_LETTER_BOX, f'e:box:{name}:0', BLUE)], [(T.B_BACK, 'go:email', None)]).inline_keyboard]))
    await save_backup(context.bot)          # على طول، عشان الإيميل ما يضيعش لو السيرفر وقف


async def free_place(uid):
    """مكان الإيميل الجديد: '' مجاني، أو رقم باقة فيها مكان، أو None لو مفيش."""
    if uid == OWNER:
        return ''
    rows, packs = await db(store.boxes, uid, default=[]), await db(store.packs, uid, default=[])
    if await db(store.boxes_today, uid, default=0) >= T.MAX_BOXES + T.PLAN_BOXES * len(packs):      # باللي خلص كمان، عشان اللي دفع ما يتحسبش عليه
        return None
    if sum(1 for row in rows if not row[3]) < T.MAX_BOXES:
        return ''
    room = [p for p in packs if p[2] > time.time() and p[3] < T.PLAN_BOXES]
    return max(room, key=lambda p: p[2])[0] if room else None


async def email_full(uid):
    return await free_place(uid) is None


def limit_screen():
    return T.EMAIL_LIMIT.format(boxes=T.PLAN_BOXES, prices=price_list()), keyboard(
        [(T.B_PLAN.format(boxes=T.PLAN_BOXES), 'e:plan', GREEN)], [(T.B_BACK, 'go:email', None)])


# ---------- باقات الإيميلات ----------
CAIRO = ZoneInfo('Africa/Cairo')
MONTH = 30 * 86400          # تليجرام بيسمح بالتجديد التلقائي كل 30 يوم بس


def day_of(until):
    return datetime.fromtimestamp(until, CAIRO).strftime('%Y-%m-%d %H:%M')


async def paused(name):
    """إيميل باقته خلصت."""
    until = await db(store.box_until, name)
    return until is not None and until <= time.time()


async def pack_number(uid, pack):
    return next((number for number, row in enumerate(await db(store.packs, uid, default=[]), 1) if row[0] == pack), 1)


async def plan_screen(uid, pack=''):
    """باقة جديدة، أو تجديد باقة موجودة."""
    row = await db(store.pack, pack) if pack else None
    if row and row[0] == uid:
        text = T.PLAN_AGAIN.format(number=await pack_number(uid, pack), state=T.PACK_ALIVE if row[1] > time.time() else T.PACK_DEAD,
                                   until=day_of(row[1]), prices=price_list())
    else:
        pack, text = '', T.PLAN.format(boxes=T.PLAN_BOXES, prices=price_list())
    return text, keyboard(*[[(T.B_PLAN_ROW.format(boxes=T.PLAN_BOXES, name=name, price=price), f'e:pick:{code}:{pack}', BLUE)]
                            for code, (name, _, price) in T.PLANS.items()], [(T.B_BACK, 'go:email', None)])


async def pay_screen(bot, uid, code, pack=''):
    """لينكات الدفع بالنجوم. التفعيل بيحصل لما تليجرام يأكد الدفع."""
    name, days, price = T.PLANS[code]
    row = await db(store.pack, pack) if pack else None
    if not row or row[0] != uid:
        pack = ''
    back, monthly = [(T.B_BACK, f'e:again:{pack}' if pack else 'e:plan', None)], days * 86400 == MONTH
    # r = تجديد باقة معينة، وn = باقة جديدة برقم خاص باللينك ده، فالخصم الشهري بيرجع لنفس الباقة
    target = f'r{pack}' if pack else f'n{secrets.token_hex(6)}'

    async def link(**extra):
        return await bot.create_invoice_link(
            title=T.PAY_TITLE.format(boxes=T.PLAN_BOXES, name=name), description=T.PAY_NOTE.format(boxes=T.PLAN_BOXES, name=name),
            payload=f'plan:{code}:{target}', provider_token='', currency='XTR', prices=[LabeledPrice(name, price)], **extra)
    try:
        rows = [[(T.B_PLAN_PAY.format(price=price), await link(), GREEN)]]
        if monthly:
            rows.append([(T.B_PLAN_AUTO.format(price=price), await link(subscription_period=MONTH), BLUE)])
    except TelegramError as error:
        log.warning("لينك الدفع: %s", error)
        return T.PAY_DOWN, keyboard(back)
    what = T.PLAN_AGAIN_NAME.format(number=await pack_number(uid, pack)) if pack else T.PLAN_NEW_NAME
    return T.PLAN_ASK.format(what=what, boxes=T.PLAN_BOXES, name=name, price=price, dollars=dollars(price)) + (
        T.PLAN_AUTO.format(price=price) if monthly else ''), keyboard(*rows, back)


async def grant(bot, uid, code, pack='', auto=0):
    """يفعّل باقة جديدة أو يمدّد الموجودة، ويبلّغ صاحبها. auto: 1 أول اشتراك شهري، 2 تجديده."""
    now, row = int(time.time()), await asyncio.to_thread(store.pack, pack) if pack else None
    again = bool(row and row[0] == uid)
    pack = pack if pack and (again or not row) else secrets.token_hex(6)
    until = max(row[1] if again else 0, now) + T.PLANS[code][1] * 86400 + (86400 if auto == 1 else 0)      # يوم سماح لحد ما الخصم الجديد يوصل
    short = auto or until - now < 2 * 86400          # خطة اليوم والاشتراك التلقائي مش محتاجين تنبيه «قربت تخلص»
    await asyncio.to_thread(store.set_pack, pack, uid, now, until, 1 if short else 0)
    text = T.PLAN_RENEWED.format(number=await pack_number(uid, pack), until=day_of(until)) if again else T.PLAN_ON.format(
        boxes=T.PLAN_BOXES, until=day_of(until))
    await tell(bot, uid, text, keyboard([(T.B_EMAIL, 'go:email', GREEN)]))
    await save_backup(bot)
    return pack, until


async def credit(bot, user, payload, charge, stars, kind=0):
    """يفعّل أو يجدّد بعد دفعة مؤكدة من تليجرام، ونفس الدفعة ما بتتحسبش مرتين. kind: 0 مرة واحدة، 1 أول اشتراك، 2 تجديد تلقائي."""
    code, _, target = payload.removeprefix('plan:').partition(':')
    if code not in T.PLANS:
        return
    key = hashlib.sha256(charge.encode()).hexdigest()[:20]
    if target.startswith('r'):
        pack = target[1:]
    else:
        pack = hashlib.sha256(f'{target}:{user.id}'.encode()).hexdigest()[:12]
        if kind == 0 and await asyncio.to_thread(store.pack, pack):      # دفع تاني من نفس اللينك: باقة تانية
            pack = key[:12]
        elif kind == 1 and await asyncio.to_thread(store.pack, pack):
            kind = 2
    row = await asyncio.to_thread(store.pack, pack)
    if row and row[0] != user.id:
        pack = key[:12]
    if not await asyncio.to_thread(store.add_payment, key, charge, user.id, code, stars, int(kind > 0), pack):
        return
    _, until = await grant(bot, user.id, code, pack, kind)
    await tell(bot, OWNER, T.PAID_NEW.format(
        kind=T.PAID_KINDS[kind], name=html.escape(user.full_name), username=f'@{user.username}' if user.username else '', id=user.id,
        boxes=T.PLAN_BOXES, plan=T.PLANS[code][0], price=stars, until=day_of(until)),
        keyboard([(T.B_PM_OPEN, f'https://t.me/{user.username}', BLUE)] if user.username else [], [(T.B_REFUND, f'o:refund:{key}', None)]))


async def check_stars(bot):
    """يراجع سجل النجوم عند تليجرام: أي دفعة وصلت وخطتها ما اتفعّلتش (السيرفر وقف مثلًا) بتتفعّل."""
    place = int(await asyncio.to_thread(store.get, 'star_place') or 0)
    while True:
        rows = (await bot.get_star_transactions(offset=place, limit=100)).transactions
        returned = {row.id for row in rows if row.receiver}
        for row in rows:
            if time.time() - row.date.timestamp() < 120:          # لسه واصلة، الرسالة العادية هتفعّلها
                return
            payload = getattr(row.source, 'invoice_payload', None) or ''
            if payload.startswith('plan:') and row.id not in returned:
                await credit(bot, row.source.user, payload, row.id, row.amount, 1 if row.source.subscription_period else 0)
            place += 1
            await asyncio.to_thread(store.put, 'star_place', str(place))
        if len(rows) < 100:
            return


async def watch_stars(bot):
    while True:
        try:
            if box.READY:
                await check_stars(bot)
        except Exception as error:
            log.warning("مراجعة النجوم: %s: %s", type(error).__name__, str(error)[:200])
        await asyncio.sleep(300)


async def pay(update: Update, context: Context):
    """الدفع قبل أي فحص تاني، عشان اللي دفع ياخد خطته مهما حصل."""
    ask, message = update.pre_checkout_query, update.message
    if ask:
        code = ask.invoice_payload.removeprefix('plan:').partition(':')[0]
        good = code in T.PLANS and ask.currency == 'XTR' and ask.total_amount == T.PLANS[code][2] and box.READY
        await ask.answer(ok=good, error_message=None if good else T.PLAN_BAD)
        raise ApplicationHandlerStop
    paid = message and message.successful_payment
    if not paid:
        return
    kind = 1 if paid.is_first_recurring else 2 if paid.is_recurring else 0
    await credit(context.bot, message.from_user, paid.invoice_payload, paid.telegram_payment_charge_id, paid.total_amount, kind)
    raise ApplicationHandlerStop


async def pay_support(update: Update, context: Context):
    context.user_data['wait'] = ('contact',)
    await step(update.message, T.PAY_SUPPORT, home_key())


async def refund(message, bot, page, key):
    """المالك بيرجّع نجوم دفعة، ومدتها بتتخصم من الاشتراك."""
    row = await db(store.payment, key)
    if not row or row[4]:
        await edit(message, T.REFUND_FAIL)
        return
    charge, uid, code, stars, _, sub, pack = row
    person = await db(store.person, uid) or {'id': uid, 'name': '', 'username': ''}
    plan, days = (T.PLANS[code][0], T.PLANS[code][1]) if code in T.PLANS else (code, 0)
    if page == 'refund':
        await edit(message, T.REFUND_ASK.format(price=stars, name=label(person), plan=plan), keyboard([(T.B_REFUND_YES, f'o:refundyes:{key}', RED)], [(T.B_MAIL_HIDE, 'o:hide', None)]))
        return
    try:
        await bot.refund_star_payment(uid, charge)
        if sub:          # عشان ما يتخصمش منه تاني
            try:
                await bot.edit_user_star_subscription(uid, charge, True)
            except TelegramError as error:
                log.warning("وقف الاشتراك: %s", error)
    except TelegramError as error:
        log.warning("رجوع النجوم: %s", error)
        await edit(message, T.REFUND_FAIL)
        return
    await asyncio.to_thread(store.paid_back, key)
    found, now = await db(store.pack, pack), int(time.time())
    if found:
        until = max(found[1] - days * 86400, now)
        await asyncio.to_thread(store.set_pack, pack, uid, now, until, 2 if until <= now + 86400 else 0)
    await tell(bot, uid, T.REFUND_TOLD.format(price=stars, plan=plan))
    await edit(message, T.REFUND_DONE.format(price=stars, name=label(person)))
    await save_backup(bot)


async def on_plan_admin(message, bot, page, value):
    """المالك بس، الفحص في on_admin."""
    clock = int(time.time())
    if page == 'subs':
        count, start, rows = await db(store.all_packs, clock, int(value or 0) * PAGE, PAGE, default=(0, 0, []))
        sales, stars = await db(store.stars, default=(0, 0))
        await edit(message, T.SUBS.format(count=count, sales=sales, stars=stars), keyboard(
            *[[(f'{(name or str(uid))[:24]}  ·  {day_of(until)[:10]}', f'o:give:{uid}', BLUE)] for uid, name, until in rows],
            turn_keys(start // PAGE, count, PAGE, 'o:subs:{}'), [(T.B_BACK, 'o:home')]))
        return
    target, *rest = value.split(':')
    uid, rest = int(target), rest + ['', '', '']
    person = await db(store.person, uid) or {'id': uid, 'name': '', 'username': ''}
    name, packs = label(person), await db(store.packs, uid, default=[])
    if page in ('giveask', 'giveyes') and rest[0] in T.PLANS:
        code, pack, mark = rest[:3]
        old = next((row[2] for row in packs if row[0] == pack), 0)
        now = str(old if pack else len(packs))       # بتتغير بعد التفعيل، فالدوسة التانية ما بتفعّلش مرتين
        back = [(T.B_BACK, f'o:pack:{uid}:{pack}' if pack else f'o:give:{uid}', None)]
        if page == 'giveyes' and mark == now:
            _, until = await grant(bot, uid, code, pack)
            await edit(message, T.ORDER_DONE.format(name=name, until=day_of(until)), keyboard([(T.B_BACK, f'o:give:{uid}', None)]))
            return
        if page == 'giveask':
            await edit(message, T.PLAN_GIVE_ASK.format(boxes=T.PLAN_BOXES, plan=T.PLANS[code][0], name=name, until=day_of(
                max(old, clock) + T.PLANS[code][1] * 86400)), keyboard([(T.B_PLAN_GIVE_YES, f'o:giveyes:{uid}:{code}:{pack}:{now}', GREEN)], back))
            return
    number, row = next(((n, r) for n, r in enumerate(packs, 1) if r[0] == rest[0]), (0, None))
    if row and page == 'stop':
        await edit(message, T.PLAN_STOP_ASK.format(number=number, name=name), keyboard(
            [(T.B_PLAN_STOP_YES, f'o:stopyes:{uid}:{row[0]}', RED)], [(T.B_BACK, f'o:pack:{uid}:{row[0]}', None)]))
        return
    if row and page == 'stopyes':
        await db(store.set_pack, row[0], uid, clock, clock, 2)
        packs = await db(store.packs, uid, default=[])
    if row and page == 'pack':
        alive = row[2] > clock
        await edit(message, T.PACK_CARD.format(number=number, name=name, state=T.PACK_ALIVE if alive else T.PACK_DEAD, until=day_of(row[2]), used=row[3]), keyboard(
            *[[(plan[0], f'o:giveask:{uid}:{code}:{row[0]}', BLUE)] for code, plan in T.PLANS.items()],
            [(T.B_PLAN_STOP, f'o:stop:{uid}:{row[0]}', RED)] if alive else [], [(T.B_BACK, f'o:give:{uid}', None)]))
        return
    lines = [(T.PACK_LINE if until > clock else T.PACK_LINE_OVER).format(number=n, used=used, boxes=T.PLAN_BOXES, until=day_of(until))
             for n, (_, _, until, used) in enumerate(packs, 1)]
    await edit(message, T.PLAN_GIVE.format(name=name, packs='\n'.join(lines) or T.PLAN_GIVE_NONE), keyboard(
        *[[(T.B_PACK.format(number=n, until=day_of(until)[:10]), f'o:pack:{uid}:{pack}', None)] for n, (pack, _, until, _) in enumerate(packs[:20], 1)],
        *[[(plan[0], f'o:giveask:{uid}:{code}', BLUE)] for code, plan in T.PLANS.items()], [(T.B_BACK, 'o:subs:0', None)]))


async def watch_plans(bot):
    """ينبّه قبل نهاية كل باقة بيوم، ولما تخلص. باقة اليوم بيتبلّغ صاحبها لما تخلص بس."""
    while True:
        now = int(time.time())
        for pack, uid, until in await db(store.packs_to_tell, now, now + 86400, default=[]):
            over, number = until <= now, await pack_number(uid, pack)
            await db(store.told_pack, pack, 2 if over else 1)
            await tell(bot, uid, (T.PLAN_OVER if over else T.PLAN_SOON).format(number=number, until=day_of(until)),
                       keyboard([(T.B_PLAN_RENEW.format(number=number), f'e:again:{pack}', GREEN)]))
        await db(store.clean_packs, now - 7 * 86400)
        await asyncio.sleep(300)


async def on_email(update: Update, context: Context):
    query = update.callback_query
    uid, message = query.from_user.id, query.message
    await query.answer()
    context.user_data.pop('wait', None)
    page, _, value = query.data[2:].partition(':')
    if page == 'open':          # من تحت رسالة في الشات: الرسالة تفضل مكانها
        name, _, number = value.partition(':')
        await panel(context.bot, uid, *await box_screen(uid, name, int(number or 0)), fresh=True)
        return
    if not box.READY:
        await edit(message, T.EMAIL_OFF, home_key())
    elif page in ('plan', 'again') or page == 'pick' and value.partition(':')[0] not in T.PLANS:
        await edit(message, *await plan_screen(uid, value if page == 'again' else ''))
    elif page == 'me' and uid != OWNER:
        await edit(message, *await my_plan_screen(uid))
    elif page == 'list':
        await edit(message, *await emails_screen(uid, int(value or 0)))
    elif page == 'pick':
        code, _, pack = value.partition(':')
        await edit(message, *await pay_screen(context.bot, uid, code, pack))
    elif page in ('new', 'type') and await email_full(uid):
        await edit(message, *limit_screen())
    elif page == 'new':
        await edit(message, *await kind_screen(uid))
    elif page == 'type':
        context.user_data['wait'] = ('email',)
        await edit(message, T.EMAIL_ASK.format(domain=box.DOMAIN),
                   keyboard([(T.B_BACK, 'go:email', None)]))
    elif page == 'box':
        name, _, number = value.partition(':')
        await edit(message, *await box_screen(uid, name, int(number or 0)))
    elif page == 'read':
        row = await db(store.letter, value, uid)
        if row and await paused(row[0]):
            await edit(message, *await box_screen(uid, row[0]))
            return
        await edit(message, *(letter_screen(*row[:6]) if row else (T.LETTER_GONE, keyboard([(T.B_BACK, 'go:email', None)]))))
    elif page == 'drop' and await db(store.box_owner, value) == uid:
        await edit(message, T.EMAIL_DROP_ASK.format(address=address_of(value)), keyboard(
            [(T.B_EMAIL_DROP_YES, f'e:dropyes:{value}', RED)], [(T.B_BACK, f'e:box:{value}:0', None)]))
    else:
        if page == 'dropyes':
            await db(store.drop_box, value, uid)
        await edit(message, *await emails_screen(uid))


async def deliver_letter(bot, mark, raw):
    """يحفظ الرسالة عند أصحابها ويبعتها لهم. رسايل الأسامي اللي مش في البوت بتتساب في الصندوق."""
    try:
        names, letter = await asyncio.to_thread(box.read, raw)
    except Exception:
        log.exception("رسالة إيميل مش مقروءة")
        return
    for name in names:
        uid = await asyncio.to_thread(store.box_owner, name)
        key = hashlib.sha256(f'{mark}:{name}'.encode()).hexdigest()[:20]
        if uid is None or not await asyncio.to_thread(store.add_letter, key, name, *letter.values()) or await paused(name):
            continue
        try:
            text, markup = letter_screen(name, *letter.values(), fresh=True)
            await bot.send_message(uid, text, reply_markup=markup)
        except TelegramError as error:
            log.warning("توصيل إيميل: %s", type(error).__name__)      # محفوظة في إيميلاته على أي حال


mail_thread = ThreadPoolExecutor(1)      # مكان لوحده، عشان الانتظار ما يعطّلش باقي البوت


def on_mail_thread(work, *args):
    return asyncio.get_running_loop().run_in_executor(mail_thread, work, *args)


async def check_mail(bot, mailbox):
    marks = json.loads(await asyncio.to_thread(store.get, 'mail_marks') or '{}')
    for folder, mark, raw in await on_mail_thread(mailbox.new, marks):
        if raw:
            await deliver_letter(bot, f"{folder}:{mark}", raw)
        marks[folder] = mark
        await asyncio.to_thread(store.put, 'mail_marks', json.dumps(marks))


async def watch_mail(bot):
    mailbox, version = None, None
    while True:
        if version != mail_state['version']:          # صندوق جديد اتوصل
            if mailbox:
                await on_mail_thread(mailbox.close)
            mailbox, version = box.Mailbox(), mail_state['version']
        if not box.READY:
            await asyncio.sleep(5)
            continue
        try:
            await check_mail(bot, mailbox)
            mail_state['error'] = ''
            await on_mail_thread(mailbox.wait, 15)
        except Exception as error:
            mail_state['error'] = f'{type(error).__name__}: {error}'[:150]
            log.warning("صندوق الإيميلات: %s", mail_state['error'])
            for _ in range(12):
                if version == mail_state['version']:
                    await asyncio.sleep(5)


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
    share['bot'] = app.bot.username
    await load_backup(app.bot)
    await load_mailbox()
    await db(store.old_plans, T.MAX_BOXES)
    try:
        await app.bot.do_api_request('setMySettings', api_kwargs={'can_connect_to_business': True})
    except TelegramError as error:
        log.warning("تفعيل التوصيل بالخاص: %s", error)
    for work in (sweep(), keep_saving(app.bot), close_idle(app.bot), stay_awake(), watch_mail(app.bot), watch_plans(app.bot), watch_stars(app.bot)):
        tasks.add(asyncio.create_task(work))
    try:          # اللي بيظهر في الشات قبل Start. الصورة نفسها بتتحط من BotFather
        if (await app.bot.get_my_description()).description != T.BEFORE_START:
            await app.bot.set_my_description(T.BEFORE_START)
    except TelegramError as error:
        log.warning("وصف البوت: %s", error)
    commands = [BotCommand('start', 'القائمة الرئيسية'), BotCommand('pdf', 'صور إلى PDF'),
                BotCommand('phone', 'فحص رقم'), BotCommand('qr', 'عمل QR'), BotCommand('help', 'إزاي تستخدم البوت'),
                BotCommand('wake', 'صحّي البوت')]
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
    app.add_handler(TypeHandler(Update, pay), group=-5)
    app.add_handler(TypeHandler(Update, guard_group), group=-4)
    app.add_handler(TypeHandler(Update, personal), group=-3)
    app.add_handler(TypeHandler(Update, track), group=-2)
    app.add_handler(TypeHandler(Update, gate), group=-1)
    new, private = filters.UpdateType.MESSAGE, filters.ChatType.PRIVATE
    for name, handler in (('start', start), ('help', show_help), ('id', show_id), ('wake', wake), ('qr', qr_command),
                          ('pdf', pdf_command), ('phone', phone_command), ('admin', admin), ('paysupport', pay_support)):
        app.add_handler(CommandHandler(name, handler, filters=new & private))
    app.add_handler(MessageHandler(new & private & filters.CONTACT, contact_shared))
    files = filters.AUDIO | filters.VOICE | filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.VIDEO_NOTE | filters.Document.ALL
    app.add_handler(MessageHandler(new & private & files & ~filters.CaptionRegex(r'https?://'), on_media))
    app.add_handler(MessageHandler(new & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_text))
    for pattern, handler in ((r'^d:[hmlac]:', on_download), (r'^(a:|v:(tools|back)$)', on_under_video), (r'^v:', on_vault), (r'^r:', on_reset), (r'^i:', on_invite), (r'^e:', on_email), (r'^c:', on_channel), (r'^[ts]:', on_tool),
                             (r'^p:', on_photo_tool), (r'^f:', on_doc), (r'^go:', on_go), (r'^o:', on_admin), (r'', on_old)):
        app.add_handler(CallbackQueryHandler(handler, pattern=pattern))
    app.add_error_handler(on_error)
    return app


# ---------- استقبال الرسايل ----------
# تليجرام بيبعت الرسالة على لينك السيرفر، فلو نايم الرسالة نفسها بتصحّيه.
HOST = os.environ.get('RENDER_EXTERNAL_URL', '').rstrip('/')
HOOK_SECRET = hashlib.sha256(f'hook:{TOKEN}'.encode()).hexdigest()
hook = {'app': None, 'loop': None}
hook_ready, hook_lock = threading.Event(), threading.Lock()
received = OrderedDict()         # تليجرام ممكن يكرر الرسالة لو السيرفر اتأخر وهو بيصحى


@app_flask.route('/telegram', methods=['POST'])
def telegram_hook():
    if not hmac.compare_digest(request.headers.get('X-Telegram-Bot-Api-Secret-Token', '').encode(), HOOK_SECRET.encode()):
        return '', 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('update_id'), int):
        return '', 400
    if not hook_ready.wait(40):
        return '', 503           # لسه بيصحى، تليجرام هيبعتها تاني
    with hook_lock:
        if data['update_id'] not in received:
            update = Update.de_json(data, hook['app'].bot)
            asyncio.run_coroutine_threadsafe(hook['app'].update_queue.put(update), hook['loop']).result(10)
            received[data['update_id']] = True
            while len(received) > 2000:
                received.popitem(last=False)
    return ''


async def run_hook(app):
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    for sign in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sign, stop.set)
    async with app:
        await set_menu(app)
        await app.start()
        hook.update(app=app, loop=loop)
        hook_ready.set()
        try:
            # بيفضل متسجل والبوت نايم، فما بنمسحوش وقت القفل
            await app.bot.set_webhook(f'{HOST}/telegram', secret_token=HOOK_SECRET, allowed_updates=Update.ALL_TYPES)
            print("البوت شغال ومستني الرسايل")
            await stop.wait()
        finally:
            hook_ready.clear()
            await app.stop()
            await before_stop(app)


def run_web():
    app_flask.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))


def main():
    if not TOKEN:
        raise SystemExit("ناقص TELEGRAM_BOT_TOKEN في إعدادات الاستضافة (Environment).")
    threading.Thread(target=run_web, daemon=True).start()
    print("البوت بيشتغل...")
    if HOST.startswith('https://'):
        asyncio.run(run_hook(build()))
        return
    build().run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
