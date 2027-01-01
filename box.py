"""إيميلات المستخدمين: كل إيميلات الدومين بتوصل لصندوق واحد (Catch-all)، والبوت يقرا منه ويوزّع.

المالك بيوصّل الصندوق من البوت نفسه. أو من Render > Environment:
MAIL_USER       الصندوق اللي بيستقبل كل حاجة، زي inbox@example.com
MAIL_PASSWORD   الباسورد بتاعه
MAIL_HOST       اختياري، والأساسي Hostinger
"""
import email
import email.policy
import email.utils
import html
import imaplib
import os
import re
import select
import time
from html.parser import HTMLParser

USER = os.environ.get('MAIL_USER', '').strip().lower()
PASSWORD = os.environ.get('MAIL_PASSWORD', '').strip()
HOST = os.environ.get('MAIL_HOST', '').strip() or 'imap.hostinger.com'
DOMAIN = USER.partition('@')[2]
READY = bool(DOMAIN and PASSWORD)

MAX_BYTES, MAX_BODY = 400_000, 3000


def setup(user, password):
    """يغيّر الصندوق من غير إعادة تشغيل."""
    global USER, PASSWORD, DOMAIN, READY
    USER, PASSWORD = user.strip().lower(), password.strip()
    DOMAIN = USER.partition('@')[2]
    READY = bool(DOMAIN and PASSWORD)


NAME = re.compile(r'[a-z0-9](?:[a-z0-9]|[._-](?=[a-z0-9])){2,29}')
# أسامي بتتحكم في الدومين أو بتخلي الناس تفتكرها الإدارة
RESERVED = {'abuse', 'billing', 'contact', 'hostmaster', 'help', 'info', 'mail', 'mailer-daemon', 'no-reply', 'noreply', 'office',
            'owner', 'postmaster', 'root', 'sales', 'ssl', 'webmaster', 'www'}
RESERVED_PART = re.compile(r'admin|support|security|postmaster|webmaster|hostmaster')


def clean_name(text):
    """يرجّع الاسم جاهز، أو None لو مش مقبول."""
    name, at, domain = text.strip().lower().partition('@')
    if at and domain != DOMAIN or not NAME.fullmatch(name):
        return None
    return name


def taken_by_us(name):
    return name in RESERVED or bool(RESERVED_PART.search(name)) or name == USER.partition('@')[0]


# ---------- قراءة الرسالة ----------
class Page(HTMLParser):
    """كلام الصفحة، واللينكات اللي فيها."""
    def __init__(self):
        super().__init__()
        self.text, self.links, self.skip, self.link = [], [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script', 'title'):
            self.skip += 1
        elif tag in ('br', 'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'table'):
            self.text.append('\n')
        elif tag == 'td':
            self.text.append(' ')
        elif tag == 'a':
            self.link = [dict(attrs).get('href') or '', '']

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'title'):
            self.skip = max(0, self.skip - 1)
        elif tag == 'a' and self.link:
            self.links.append(tuple(self.link))
            self.link = None

    def handle_data(self, data):
        if not self.skip:
            self.text.append(re.sub(r'\s+', ' ', data))
            if self.link:
                self.link[1] += data


CODE_WORDS = r'(?:code|otp|pin|passcode|verification|verify|confirm\w*|كود|رمز|الرمز|التحقق|التأكيد|تأكيد)'
DIGITS = r'(?<![\w.,/#-])(?:[A-Z]{1,3}-)?(\d{3}[ -]\d{3}|\d{4,8})(?![\w/-]|[.,]\d)'


def find_code(subject, body):
    """كود التحقق، لو في كلام يدل إنه كود."""
    whole = f'{subject}\n{body}'
    if not re.search(CODE_WORDS, whole, re.I):
        return ''
    best = None
    for found in re.finditer(DIGITS, whole):
        code = re.sub(r'\D', '', found[1])
        near = whole[max(0, found.start() - 120):found.end() + 60]
        score = (2 if re.search(CODE_WORDS, near, re.I) else 0) + (1 if len(code) >= 5 else 0) + (
            1 if found.start() <= len(subject) else 0) - (3 if re.fullmatch(r'(?:19|20)\d\d', code) else 0)
        if score > 0 and (best is None or score > best[0]):
            best = (score, code)
    return best[1] if best else ''


def find_link(links):
    for address, text in links:
        if address.startswith('https://') and len(address) <= 2000 and re.search(
                r'verify|confirm|activate|تأكيد|تفعيل|تحقق', f'{text} {address}', re.I) and not re.search(r'unsubscribe', address, re.I):
            return address
    return ''


def body_of(message):
    plain, page = '', Page()
    for part in message.walk():
        kind = part.get_content_type()
        if part.is_multipart() or part.get_content_disposition() == 'attachment' or kind not in ('text/plain', 'text/html'):
            continue
        try:
            text = part.get_content()
        except (LookupError, ValueError):
            text = (part.get_payload(decode=True) or b'').decode('utf-8', 'replace')
        if kind == 'text/plain':
            plain += text
        else:
            page.feed(text)
    text = plain if plain.strip() else html.unescape(''.join(page.text))
    lines = [re.sub(r'[ \t\u200b-\u200d\u00ad\u034f\xa0]+', ' ', line).strip() for line in text.splitlines()]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    return text, page.links + [(link, '') for link in re.findall(r'https://[^\s<>"\')]+', plain)]


def read(raw):
    """(الأسامي اللي الرسالة ليها, تفاصيل الرسالة)."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    fields = [str(value) for head in ('To', 'Cc', 'Delivered-To', 'X-Original-To', 'Envelope-To', 'X-Forwarded-To')
              for value in message.get_all(head, [])]
    names = {address.lower().partition('@')[0] for _, address in email.utils.getaddresses(fields)
             if address.lower().endswith('@' + DOMAIN)}
    subject = re.sub(r'\s+', ' ', str(message.get('Subject', ''))).strip()[:200]
    body, links = body_of(message)
    return names, {'sender': str(message.get('From', ''))[:150], 'subject': subject, 'body': body[:MAX_BODY],
                   'code': find_code(subject, body), 'link': find_link(links)}


# ---------- الصندوق ----------
class Mailbox:
    """بيقرا الجديد بس، ومن غير ما يمسح أو يعلّم على حاجة في الصندوق."""
    def __init__(self, user='', password=''):
        self.con, self.folders, self.login = None, [], (user or USER, password or PASSWORD)

    def connect(self):
        con = imaplib.IMAP4_SSL(HOST, timeout=30)
        con.login(*self.login)
        self.live = b'IDLE' in b' '.join(part for part in con.capability()[1] if part).upper()
        self.con, self.folders = con, []
        for line in con.list()[1]:
            found = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) "?([^"]+)"?$', line) if isinstance(line, bytes) else None
            if found and (rb'\Junk' in found[1] or re.search(rb'(?i)(^|[./])(junk|spam)$', found[2])):
                self.folders.append(found[2].decode())      # الأكواد ساعات بتروح للمزعج
        self.folders.append('INBOX')          # الأخير، عشان نفضل مستنيين عليه

    def close(self):
        con, self.con = self.con, None
        try:
            if con:
                con.logout()
        except Exception:
            pass

    def wait(self, seconds):
        """يستنى لحد ما رسالة توصل، والسيرفر هو اللي بيبلّغنا (IDLE)."""
        if not self.live or self.con is None:
            time.sleep(3)
            return
        try:
            self.con.send(b'WAIT1 IDLE\r\n')
            while True:
                line = self.con.readline()
                if line.startswith(b'+'):
                    break
                if not line or line.startswith(b'WAIT1'):
                    raise OSError('IDLE refused')
            end = time.monotonic() + seconds
            pending = getattr(self.con.sock, 'pending', lambda: 0)
            while time.monotonic() < end:
                if not pending() and not select.select([self.con.sock], [], [], max(0, end - time.monotonic()))[0]:
                    break
                line = self.con.readline()
                if not line:
                    raise OSError('closed')
                if b'EXISTS' in line or b'RECENT' in line:
                    break
            self.con.send(b'DONE\r\n')
            while not (line := self.con.readline()).startswith(b'WAIT1'):
                if not line:
                    raise OSError('closed')
        except Exception:
            self.close()
            raise

    def new(self, marks, limit=20):
        """marks: آخر رسالة اتقرت في كل فولدر. بيرجّع [(فولدر, العلامة, محتوى الرسالة)]."""
        try:
            if self.con is None:
                self.connect()
            letters = []
            for folder in self.folders:
                if self.con.select(f'"{folder}"', readonly=True)[0] != 'OK':
                    continue
                era = (self.con.response('UIDVALIDITY')[1] or [b'0'])[0].decode()
                old_era, _, last = marks.get(folder, '').partition(':')
                if old_era != era:                 # أول مرة: نبدأ من دلوقتي، والقديم ما يتوزعش
                    every = self.con.uid('SEARCH', 'ALL')[1][0].split()
                    letters.append((folder, f'{era}:{int(every[-1]) if every else 0}', None))
                    continue
                found = self.con.uid('SEARCH', 'UID', f'{int(last) + 1}:*')[1][0].split()
                for number in sorted(int(n) for n in found if int(n) > int(last))[:limit]:
                    data = self.con.uid('FETCH', str(number), f'(BODY.PEEK[]<0.{MAX_BYTES}>)')[1]
                    raw = next((item[1] for item in data if isinstance(item, tuple)), None)
                    letters.append((folder, f'{era}:{number}', raw))
            return letters
        except Exception:
            self.close()
            raise
