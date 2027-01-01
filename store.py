"""تخزين المستخدمين والإحصائيات: ملف بيتحفظ نسخة منه في شات المالك، أو Postgres لو DATABASE_URL موجود.
بيتخزن رقم المستخدم واسمه ويوزره وعدد عملياته بس، من غير روابط ولا ملفات ولا رسايل."""
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS users (id BIGINT PRIMARY KEY, joined TEXT NOT NULL, last_day TEXT NOT NULL,"
    " used INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0, state INTEGER NOT NULL DEFAULT 0,"
    " name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '')",
    "CREATE TABLE IF NOT EXISTS vaults (uid BIGINT PRIMARY KEY, lock TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS vault_files (id TEXT PRIMARY KEY, uid BIGINT NOT NULL, file_id TEXT NOT NULL,"
    " message_id BIGINT NOT NULL, added TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS vault_rescue (uid BIGINT PRIMARY KEY, spare TEXT NOT NULL, phone TEXT NOT NULL,"
    " ready_at BIGINT NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS invites (uid BIGINT PRIMARY KEY, by_uid BIGINT NOT NULL, day TEXT NOT NULL,"
    " ok INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS payouts (id TEXT PRIMARY KEY, uid BIGINT NOT NULL, amount INTEGER NOT NULL,"
    " state TEXT NOT NULL, day TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mails (id TEXT PRIMARY KEY, uid BIGINT NOT NULL, name TEXT NOT NULL, username TEXT NOT NULL,"
    " kind TEXT NOT NULL, body TEXT NOT NULL, file_id TEXT NOT NULL, added TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS boxes (name TEXT PRIMARY KEY, uid BIGINT NOT NULL, added TEXT NOT NULL, gone INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS letters (id TEXT PRIMARY KEY, box TEXT NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,"
    " body TEXT NOT NULL, code TEXT NOT NULL, link TEXT NOT NULL, added TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS channels (id BIGINT PRIMARY KEY, uid BIGINT NOT NULL, title TEXT NOT NULL, link TEXT NOT NULL, added TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS groups_ (id BIGINT PRIMARY KEY, uid BIGINT NOT NULL, title TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS guards (uid BIGINT PRIMARY KEY, link TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)",
    "CREATE TABLE IF NOT EXISTS friends (uid BIGINT NOT NULL, peer BIGINT NOT NULL, PRIMARY KEY (uid, peer))",
    "CREATE TABLE IF NOT EXISTS plans (uid BIGINT PRIMARY KEY, until BIGINT NOT NULL, told INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS packs (id TEXT PRIMARY KEY, uid BIGINT NOT NULL, start BIGINT NOT NULL, until BIGINT NOT NULL,"
    " told INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS payments (id TEXT PRIMARY KEY, charge TEXT NOT NULL, uid BIGINT NOT NULL, plan TEXT NOT NULL,"
    " stars INTEGER NOT NULL, day TEXT NOT NULL, back INTEGER NOT NULL DEFAULT 0, sub INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS visitors (uid BIGINT PRIMARY KEY, by_uid BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
ON, MUTED, BLOCKED = 0, 1, 2
CARD = "id, name, username, last_day, total, state, gone_at"


def today():
    return datetime.now(ZoneInfo('Africa/Cairo')).strftime('%Y-%m-%d')


class Store:
    def __init__(self, url=''):
        self.url, self.lock, self.con = url, threading.Lock(), None
        self.permanent = bool(url)
        self.dirty = False      # في تغيير لسه ما اتحفظش
        self.file = os.path.join(tempfile.gettempdir(), 'video_bot.db')

    def _open(self):
        if self.url:
            import psycopg
            self.con = psycopg.connect(self.url, autocommit=True, connect_timeout=15, prepare_threshold=None)
        else:
            self.con = sqlite3.connect(self.file, check_same_thread=False, isolation_level=None)
        for line in SCHEMA:
            self.con.execute(line)
        for column in ("users ADD COLUMN gone_at TEXT NOT NULL DEFAULT ''",
                       "vault_files ADD COLUMN place BIGINT NOT NULL DEFAULT 0",      # أعمدة ماكانتش في النسخ القديمة
                       "invites ADD COLUMN pay TEXT NOT NULL DEFAULT ''",
                       "boxes ADD COLUMN pack TEXT NOT NULL DEFAULT ''",
                       "payments ADD COLUMN sub INTEGER NOT NULL DEFAULT 0", "payments ADD COLUMN pack TEXT NOT NULL DEFAULT ''"):
            try:
                self.con.execute("ALTER TABLE " + column)
            except Exception:
                pass

    def run(self, sql, *args):
        if self.url:
            sql = sql.replace('?', '%s')
        with self.lock:
            for attempt in (1, 2):   # القواعد المجانية بتقفل الاتصال لما تنام، فنفتحه تاني
                try:
                    if self.con is None:
                        self._open()
                    cursor = self.con.execute(sql, args)
                    if not sql.startswith('SELECT'):
                        self.dirty = True
                    return cursor.fetchall() if cursor.description else []
                except Exception:
                    try:
                        if self.con is not None:
                            self.con.close()
                    except Exception:
                        pass
                    self.con = None
                    if attempt == 2:
                        raise

    def snapshot(self):
        with self.lock:
            if self.con is None:
                self._open()
            self.dirty = False
            return self.con.serialize()

    def restore(self, data):
        """يرجّع نسخة محفوظة. يرجّع False لو الملف تالف، ومن غير ما يلمس الموجود."""
        try:
            test = sqlite3.connect(':memory:')
            test.deserialize(data)
            test.execute("SELECT id, joined, last_day, used, total, state, name, username FROM users LIMIT 1")
            test.execute("SELECT name, value FROM settings LIMIT 1")
            test.close()
        except sqlite3.Error:
            return False
        with self.lock:
            if self.con is not None:
                self.con.close()
            with open(self.file, 'wb') as f:
                f.write(data)
            self._open()
            self.dirty = False
        return True

    def seen(self, uid, name='', username=''):
        day = today()
        self.run("INSERT INTO users (id, joined, last_day, name, username) VALUES (?, ?, ?, ?, ?)"
                 " ON CONFLICT (id) DO UPDATE SET"
                 " name = CASE WHEN excluded.name = '' THEN users.name ELSE excluded.name END,"
                 " username = CASE WHEN excluded.name = '' THEN users.username ELSE excluded.username END,"
                 " used = CASE WHEN users.last_day = excluded.last_day THEN users.used ELSE 0 END,"
                 " last_day = excluded.last_day,"
                 " state = CASE WHEN users.state = 2 THEN 0 ELSE users.state END", uid, day, day, name, username)

    def used_today(self, uid):
        rows = self.run("SELECT used FROM users WHERE id = ? AND last_day = ?", uid, today())
        return rows[0][0] if rows else 0

    def count(self, uid):
        self.seen(uid)
        self.run("UPDATE users SET used = used + 1, total = total + 1 WHERE id = ?", uid)

    def state(self, uid):
        rows = self.run("SELECT state FROM users WHERE id = ?", uid)
        return rows[0][0] if rows else ON

    def set_state(self, uid, state):
        if state == BLOCKED:         # وقت أول ما عرفنا إنه قفل
            self.run("UPDATE users SET gone_at = ? WHERE id = ? AND state <> 2",
                     datetime.now(ZoneInfo('Africa/Cairo')).strftime('%Y-%m-%d %H:%M'), uid)
        self.run("UPDATE users SET state = ? WHERE id = ?", state, uid)

    def audience(self):
        return [r[0] for r in self.run("SELECT id FROM users WHERE state = 0 ORDER BY id")]

    def people(self, kind, start, count):
        """(العدد الكلي, صفحة منهم). kind: all / new / active / top / gone."""
        where, order = {'new': ("joined = ?", "total DESC"), 'active': ("last_day = ?", "used DESC"),
                        'top': ("total > 0", "total DESC"), 'gone': ("state = 2", "gone_at DESC, last_day DESC"),
                        }.get(kind, ("1 = 1", "last_day DESC, joined DESC"))
        args = (today(),) if '?' in where else ()
        size = self.run(f"SELECT COUNT(*) FROM users WHERE {where}", *args)[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run(f"SELECT {CARD} FROM users WHERE {where} ORDER BY {order}, id LIMIT ? OFFSET ?",
                                     *args, count, start)

    def find(self, text, count):
        """بحث بجزء من الاسم أو اليوزر، أو بالرقم."""
        text = text.strip().lstrip('@').lower()[:60]
        like = '%' + text.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        return self.run(f"SELECT {CARD} FROM users WHERE LOWER(name) LIKE ? ESCAPE '!' OR LOWER(username) LIKE ? ESCAPE '!'"
                        " OR CAST(id AS TEXT) = ? ORDER BY last_day DESC, id LIMIT ?", like, like, text, count) if text else []

    def crowd(self):
        """أرقام المستخدمين بس."""
        day, week = today(), (datetime.now(ZoneInfo('Africa/Cairo')) - timedelta(days=6)).strftime('%Y-%m-%d')
        row = self.run("SELECT COUNT(*), COALESCE(SUM(CASE WHEN joined = ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN joined >= ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN last_day = ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN last_day >= ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN state = 2 THEN 1 ELSE 0 END), 0) FROM users", day, week, day, week)[0]
        return dict(zip(('users', 'new', 'new_week', 'active', 'active_week', 'gone'), map(int, row)))

    def person(self, who):
        """بالرقم أو باليوزر."""
        fields = "SELECT id, name, username, joined, last_day, total, state FROM users WHERE "
        who = str(who).strip()
        rows = self.run(fields + "id = ?", int(who)) if who.isdecimal() and len(who) < 18 else \
            self.run(fields + "username <> '' AND LOWER(username) = ?", who.lstrip('@').lower())
        return dict(zip(('id', 'name', 'username', 'joined', 'last_day', 'total', 'state'), rows[0])) if rows else None

    # ---------- رسائل المستخدمين ----------
    def add_mail(self, name, uid, person, username, kind, body, file_id):
        added = datetime.now(ZoneInfo('Africa/Cairo')).strftime('%Y-%m-%d %H:%M:%S.%f')
        self.run("INSERT INTO mails (id, uid, name, username, kind, body, file_id, added) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 name, uid, person, username, kind, body, file_id, added)

    def mail_count(self):
        """(كل الرسايل, الجديد منها)."""
        row = self.run("SELECT COUNT(*), COALESCE(SUM(CASE WHEN seen = 0 THEN 1 ELSE 0 END), 0) FROM mails")[0]
        return int(row[0]), int(row[1])

    def mail_people(self, start, count):
        """(عدد الأشخاص, البداية, [(uid, الاسم, اليوزر, كل رسايله, الجديد, آخر رسالة)])."""
        size = self.run("SELECT COUNT(DISTINCT uid) FROM mails")[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run(
            "SELECT uid, MAX(name), MAX(username), COUNT(*), SUM(CASE WHEN seen = 0 THEN 1 ELSE 0 END), MAX(added) FROM mails"
            " GROUP BY uid ORDER BY MAX(added) DESC LIMIT ? OFFSET ?", count, start)

    def mails(self, uid, start, count):
        """رسايل شخص واحد، الأحدث الأول. (العدد, البداية, الصفوف)."""
        size = self.run("SELECT COUNT(*) FROM mails WHERE uid = ?", uid)[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run("SELECT id, name, username, kind, body, added, seen FROM mails WHERE uid = ?"
                                     " ORDER BY added DESC, id LIMIT ? OFFSET ?", uid, count, start)

    def mail(self, name):
        rows = self.run("SELECT kind, body, file_id FROM mails WHERE id = ?", name)
        return rows[0] if rows else None

    def read_mails(self, names):
        for name in names:
            self.run("UPDATE mails SET seen = 1 WHERE id = ?", name)

    def drop_mails(self, uid):
        self.run("DELETE FROM mails WHERE uid = ?", uid)

    def mail_last(self):
        """(عدد الرسايل, وقت آخر رسالة)."""
        row = self.run("SELECT COUNT(*), COALESCE(MAX(added), '') FROM mails")[0]
        return int(row[0]), row[1]

    def clear_mails(self, until):
        self.run("DELETE FROM mails WHERE added <= ?", until)

    # ---------- قنوات المستخدمين ----------
    def add_channel(self, chat_id, uid, title, link):
        """True لو بقت بتاعته، وFalse لو مستخدم تاني ضايفها."""
        self.run("INSERT INTO channels (id, uid, title, link, added) VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
                 chat_id, uid, title, link, today())
        self.run("UPDATE channels SET title = ?, link = ? WHERE id = ? AND uid = ?", title, link, chat_id, uid)
        return bool(self.run("SELECT 1 FROM channels WHERE id = ? AND uid = ?", chat_id, uid))

    def channels(self, uid):
        return self.run("SELECT id, title, link FROM channels WHERE uid = ? ORDER BY added, id", uid)

    def channel(self, chat_id):
        rows = self.run("SELECT id, uid, title, link FROM channels WHERE id = ?", chat_id)
        return rows[0] if rows else None

    def all_channels(self, start, count):
        size = self.run("SELECT COUNT(*) FROM channels")[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run("SELECT id, uid, title, link FROM channels ORDER BY added DESC, id LIMIT ? OFFSET ?", count, start)

    def drop_channel(self, chat_id):
        self.run("DELETE FROM channels WHERE id = ?", chat_id)

    def visit(self, uid, by):
        """دخل من لينك قنوات مستخدم. آخر لينك هو اللي بيتحسب."""
        if uid != by and self.channels(by):
            self.run("INSERT INTO visitors (uid, by_uid) VALUES (?, ?) ON CONFLICT (uid) DO UPDATE SET by_uid = excluded.by_uid", uid, by)

    def visit_channels(self, uid):
        """القنوات اللي لازم يشترك فيها عشان اللينك اللي دخل منه."""
        return self.run("SELECT c.id, c.title, c.link FROM visitors v JOIN channels c ON c.uid = v.by_uid WHERE v.uid = ? ORDER BY c.added, c.id", uid)

    def visitors(self, uid):
        return self.run("SELECT COUNT(*) FROM visitors WHERE by_uid = ?", uid)[0][0]

    # ---------- باقات الإيميلات ----------
    # كل باقة ليها بدايتها ونهايتها، وكل إيميل تابع لباقة أو مجاني (pack فاضي)
    def packs(self, uid):
        """[(رقمها, البداية, النهاية, كام إيميل فيها)] بالترتيب."""
        return self.run("SELECT p.id, p.start, p.until, COUNT(b.name) FROM packs p LEFT JOIN boxes b ON b.pack = p.id AND b.uid = p.uid AND b.gone = 0"
                        " WHERE p.uid = ? GROUP BY p.id, p.start, p.until ORDER BY p.start, p.id", uid)

    def pack(self, pack):
        """(صاحبها, النهاية) أو None."""
        rows = self.run("SELECT uid, until FROM packs WHERE id = ?", pack)
        return rows[0] if rows else None

    def set_pack(self, pack, uid, start, until, told=0):
        self.run("INSERT INTO packs (id, uid, start, until, told) VALUES (?, ?, ?, ?, ?)"
                 " ON CONFLICT (id) DO UPDATE SET until = excluded.until, told = excluded.told", pack, uid, start, until, told)

    def all_packs(self, now, start, count):
        """الباقات الشغالة، الأقرب انتهاء الأول."""
        size = self.run("SELECT COUNT(*) FROM packs WHERE until > ?", now)[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run("SELECT p.uid, COALESCE(u.name, ''), p.until FROM packs p LEFT JOIN users u ON u.id = p.uid"
                                     " WHERE p.until > ? ORDER BY p.until, p.id LIMIT ? OFFSET ?", now, count, start)

    def packs_to_tell(self, now, soon):
        """[(رقمها, صاحبها, النهاية)]. told: 1 اتقاله قربت تخلص، و2 اتقاله خلصت."""
        return self.run("SELECT id, uid, until FROM packs WHERE (until <= ? AND told < 2) OR (until <= ? AND told < 1)", now, soon)

    def told_pack(self, pack, told):
        self.run("UPDATE packs SET told = ? WHERE id = ?", told, pack)

    def clean_packs(self, now):
        """الباقات اللي خلصت ومفيهاش إيميلات."""
        self.run("DELETE FROM packs WHERE until <= ? AND told = 2 AND NOT EXISTS"
                 " (SELECT 1 FROM boxes WHERE boxes.pack = packs.id AND boxes.gone = 0)", now)

    def box_until(self, name):
        """نهاية باقة الإيميل، أو None لو مجاني."""
        rows = self.run("SELECT p.until FROM boxes b JOIN packs p ON p.id = b.pack WHERE b.name = ? AND b.gone = 0", name)
        return rows[0][0] if rows else None

    def old_plans(self, free):
        """ينقل الخطط القديمة لباقات، مرة واحدة."""
        for uid, until in self.run("SELECT uid, until FROM plans"):
            pack = f'old{uid}'
            self.run("INSERT INTO packs (id, uid, start, until) VALUES (?, ?, 0, ?) ON CONFLICT (id) DO NOTHING", pack, uid, until)
            for name, *_ in self.boxes(uid)[free:]:
                self.run("UPDATE boxes SET pack = ? WHERE name = ?", pack, name)
            self.run("DELETE FROM plans WHERE uid = ?", uid)

    def add_payment(self, key, charge, uid, plan, stars, sub=0, pack=''):
        """True لو الدفعة جديدة، عشان نفس الدفعة ما تتحسبش مرتين."""
        return bool(self.run("INSERT INTO payments (id, charge, uid, plan, stars, day, sub, pack) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                             " ON CONFLICT (id) DO NOTHING RETURNING id", key, charge, uid, plan, stars, today(), sub, pack))

    def payment(self, key):
        """(رقم الدفعة, صاحبها, الخطة, النجوم, اترجعت, اشتراك شهري, الباقة)."""
        rows = self.run("SELECT charge, uid, plan, stars, back, sub, pack FROM payments WHERE id = ?", key)
        return rows[0] if rows else None

    def paid_back(self, key):
        self.run("UPDATE payments SET back = 1 WHERE id = ?", key)

    def stars(self):
        """(عدد الدفعات, مجموع النجوم) من غير اللي اترجع."""
        return tuple(int(n) for n in self.run("SELECT COUNT(*), COALESCE(SUM(stars), 0) FROM payments WHERE back = 0")[0])

    # ---------- حماية الجروبات والخاص ----------
    def add_group(self, chat_id, uid, title):
        """يرجّع صاحب الحماية. أول واحد ضاف البوت هو صاحبها."""
        self.run("INSERT INTO groups_ (id, uid, title) VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING", chat_id, uid, title)
        return self.group(chat_id)[0]

    def group(self, chat_id):
        rows = self.run("SELECT uid, title FROM groups_ WHERE id = ?", chat_id)
        return rows[0] if rows else None

    def groups(self, uid):
        return self.run("SELECT id, title FROM groups_ WHERE uid = ? ORDER BY title, id", uid)

    def move_group(self, old, new):
        row = self.group(old)
        if row:
            self.run("DELETE FROM groups_ WHERE id = ?", old)
            self.add_group(new, *row)

    def drop_group(self, chat_id):
        self.run("DELETE FROM groups_ WHERE id = ?", chat_id)

    def guard(self, uid):
        """(رقم التوصيلة, شغالة) أو None لو مش موصّل الخاص."""
        rows = self.run("SELECT link, active FROM guards WHERE uid = ?", uid)
        return rows[0] if rows and rows[0][0] else None

    def set_guard(self, uid, link):
        self.run("INSERT INTO guards (uid, link) VALUES (?, ?) ON CONFLICT (uid) DO UPDATE SET link = excluded.link", uid, link)

    def turn_guard(self, uid):
        self.run("UPDATE guards SET active = 1 - active WHERE uid = ?", uid)

    def add_friend(self, uid, peer):
        if not self.is_friend(uid, peer):
            self.run("INSERT INTO friends (uid, peer) VALUES (?, ?) ON CONFLICT (uid, peer) DO NOTHING", uid, peer)

    def is_friend(self, uid, peer):
        return bool(self.run("SELECT 1 FROM friends WHERE uid = ? AND peer = ?", uid, peer))

    # ---------- الإيميلات ----------
    def boxes(self, uid):
        """[(الاسم, كل الرسايل, الجديد, الباقة)]."""
        return self.run("SELECT b.name, COUNT(l.id), COALESCE(SUM(CASE WHEN l.seen = 0 THEN 1 ELSE 0 END), 0), b.pack FROM boxes b"
                        " LEFT JOIN letters l ON l.box = b.name WHERE b.uid = ? AND b.gone = 0"
                        " GROUP BY b.name, b.added, b.pack ORDER BY b.added, b.name", uid)

    def boxes_today(self, uid):
        return self.run("SELECT COUNT(*) FROM boxes WHERE uid = ? AND added LIKE ?", uid, today() + '%')[0][0]

    def box_owner(self, name):
        """صاحب الإيميل الشغال، أو None."""
        rows = self.run("SELECT uid FROM boxes WHERE name = ? AND gone = 0", name)
        return rows[0][0] if rows else None

    def add_box(self, name, uid, pack=''):
        """True لو بقى بتاعه. اللي لسه محفوظ محدش يقدر يعمله، واللي اتحذف متاح لأي حد."""
        added = datetime.now(ZoneInfo('Africa/Cairo')).strftime('%Y-%m-%d %H:%M:%S.%f')
        self.run("INSERT INTO boxes (name, uid, added, pack) VALUES (?, ?, ?, ?) ON CONFLICT (name) DO NOTHING", name, uid, added, pack)
        self.run("UPDATE boxes SET uid = ?, added = ?, pack = ?, gone = 0 WHERE name = ? AND gone = 1", uid, added, pack, name)
        return self.box_owner(name) == uid

    def drop_box(self, name, uid):
        if self.box_owner(name) == uid:
            self.run("UPDATE boxes SET gone = 1 WHERE name = ?", name)
            self.run("DELETE FROM letters WHERE box = ?", name)

    def add_letter(self, key, name, sender, subject, body, code, link):
        """True لو الرسالة جديدة. بنحتفظ بآخر 30 رسالة لكل إيميل."""
        if self.run("SELECT 1 FROM letters WHERE id = ?", key):
            return False
        added = datetime.now(ZoneInfo('Africa/Cairo')).strftime('%Y-%m-%d %H:%M:%S.%f')
        self.run("INSERT INTO letters (id, box, sender, subject, body, code, link, added) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 key, name, sender, subject, body, code, link, added)
        self.run("DELETE FROM letters WHERE box = ? AND id NOT IN"
                 " (SELECT id FROM letters WHERE box = ? ORDER BY added DESC, id LIMIT 30)", name, name)
        return True

    def letters(self, name, start, count):
        size = self.run("SELECT COUNT(*) FROM letters WHERE box = ?", name)[0][0]
        start = max(0, min(start, (size - 1) // count * count))
        return size, start, self.run("SELECT id, sender, subject, code, seen FROM letters WHERE box = ?"
                                     " ORDER BY added DESC, id LIMIT ? OFFSET ?", name, count, start)

    def letter(self, key, uid):
        """الرسالة لصاحب الإيميل بس."""
        rows = self.run("SELECT l.box, l.sender, l.subject, l.body, l.code, l.link, l.added FROM letters l JOIN boxes b"
                        " ON b.name = l.box WHERE l.id = ? AND b.uid = ? AND b.gone = 0", key, uid)
        if rows:
            self.run("UPDATE letters SET seen = 1 WHERE id = ?", key)
        return rows[0] if rows else None

    # ---------- الدعوات ----------
    def invite(self, uid, by):
        """يسجّل الدعوة لو المدعو جديد فعلًا واللي دعاه مستخدم حقيقي."""
        if uid != by and not self.person(uid) and self.person(by):
            self.run("INSERT INTO invites (uid, by_uid, day) VALUES (?, ?, ?) ON CONFLICT (uid) DO NOTHING", uid, by, today())

    def confirm_invite(self, uid):
        """المدعو استخدم البوت فعلًا. يرجّع رقم اللي دعاه أول مرة بس."""
        rows = self.run("SELECT by_uid FROM invites WHERE uid = ? AND ok = 0", uid)
        if rows:
            self.run("UPDATE invites SET ok = 1 WHERE uid = ?", uid)
        return rows[0][0] if rows else None

    def invite_stats(self, uid):
        """used = دعوات اتسحبت خلاص، new = جديدة ولسه ما اتسحبتش."""
        row = self.run("SELECT COUNT(*), COALESCE(SUM(CASE WHEN i.pay <> '' THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN i.pay = '' AND i.ok = 1 AND u.state <> 2 THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN i.pay = '' AND i.ok = 1 AND u.state <> 2 AND i.day = ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN i.pay = '' AND i.ok = 1 AND u.state <> 2 AND u.username = '' THEN 1 ELSE 0 END), 0)"
                       " FROM invites i JOIN users u ON u.id = i.uid WHERE i.by_uid = ?", today(), uid)[0]
        money = dict(self.run("SELECT state, SUM(amount) FROM payouts WHERE uid = ? GROUP BY state", uid))
        joined, used, new, now, nameless = map(int, row)
        paid, waiting = int(money.get('paid') or 0), int(money.get('wait') or 0)
        return {'joined': joined, 'used': used, 'new': new, 'good': used + new, 'today': now, 'nameless': nameless,
                'paid': paid, 'waiting': waiting}

    def ask_payout(self, name, uid, amount, count):
        """يسجّل الطلب ويقفل دعواته، فما تتحسبش في أي سحب تاني."""
        self.run("INSERT INTO payouts (id, uid, amount, state, day) VALUES (?, ?, ?, 'wait', ?)", name, uid, amount, today())
        self.run("UPDATE invites SET pay = ? WHERE uid IN (SELECT i.uid FROM invites i JOIN users u ON u.id = i.uid"
                 " WHERE i.by_uid = ? AND i.pay = '' AND i.ok = 1 AND u.state <> 2 ORDER BY i.day, i.uid LIMIT ?)", name, uid, count)

    def end_payout(self, name, state):
        """يرجّع (المستخدم, المبلغ) لو الطلب كان لسه مستني. الرفض بيرجّع الدعوات للرصيد."""
        rows = self.run("SELECT uid, amount FROM payouts WHERE id = ? AND state = 'wait'", name)
        if rows:
            self.run("UPDATE payouts SET state = ? WHERE id = ?", state, name)
            if state != 'paid':
                self.run("UPDATE invites SET pay = '' WHERE pay = ?", name)
        return rows[0] if rows else None

    def invite_totals(self):
        """([(اللي اتسحب, الجديد) لكل واحد], إجمالي المدفوع, إجمالي طلبات السحب المستنية)."""
        people = self.run("SELECT SUM(CASE WHEN i.pay <> '' THEN 1 ELSE 0 END),"
                          " SUM(CASE WHEN i.pay = '' AND i.ok = 1 AND u.state <> 2 THEN 1 ELSE 0 END)"
                          " FROM invites i JOIN users u ON u.id = i.uid GROUP BY i.by_uid")
        money = dict(self.run("SELECT state, SUM(amount) FROM payouts GROUP BY state"))
        return [(int(a), int(b)) for a, b in people], int(money.get('paid') or 0), int(money.get('wait') or 0)

    # ---------- الخزنة (كل حاجة هنا متشفّرة) ----------
    def vault_lock(self, uid):
        rows = self.run("SELECT lock FROM vaults WHERE uid = ?", uid)
        return rows[0][0] if rows else None

    def set_vault_lock(self, uid, lock):
        self.run("INSERT INTO vaults (uid, lock) VALUES (?, ?) ON CONFLICT (uid) DO UPDATE SET lock = excluded.lock", uid, lock)

    def add_vault_file(self, uid, name, file_id, message_id, place):
        added = datetime.now(ZoneInfo('UTC')).isoformat()
        self.run("INSERT INTO vault_files (id, uid, file_id, message_id, added, place) VALUES (?, ?, ?, ?, ?, ?)",
                 name, uid, file_id, message_id, added, place)

    def vault_files(self, uid):
        """الأحدث الأول: (id, file_id, message_id, place)."""
        return self.run("SELECT id, file_id, message_id, place FROM vault_files WHERE uid = ? ORDER BY added DESC, id", uid)

    def drop_vault_file(self, uid, name):
        self.run("DELETE FROM vault_files WHERE uid = ? AND id = ?", uid, name)

    def drop_vault(self, uid):
        self.run("DELETE FROM vault_files WHERE uid = ?", uid)
        self.run("DELETE FROM vaults WHERE uid = ?", uid)
        self.run("DELETE FROM vault_rescue WHERE uid = ?", uid)

    def move_vault_file(self, uid, name, file_id, message_id, place):
        self.run("UPDATE vault_files SET file_id = ?, message_id = ?, place = ? WHERE uid = ? AND id = ?",
                 file_id, message_id, place, uid, name)

    def rescue(self, uid):
        """(المفتاح الاحتياطي, بصمة الرقم, وقت السماح) أو None."""
        rows = self.run("SELECT spare, phone, ready_at FROM vault_rescue WHERE uid = ?", uid)
        return rows[0] if rows else None

    def set_rescue(self, uid, spare, phone):
        self.run("INSERT INTO vault_rescue (uid, spare, phone, ready_at) VALUES (?, ?, ?, 0) ON CONFLICT (uid)"
                 " DO UPDATE SET spare = excluded.spare, phone = excluded.phone, ready_at = 0", uid, spare, phone)

    def drop_rescue(self, uid):
        self.run("DELETE FROM vault_rescue WHERE uid = ?", uid)

    def set_reset(self, uid, ready_at):
        self.run("UPDATE vault_rescue SET ready_at = ? WHERE uid = ?", ready_at, uid)

    def due_resets(self, now):
        return [r[0] for r in self.run("SELECT uid FROM vault_rescue WHERE ready_at > 0 AND ready_at <= ?", now)]

    def stats(self):
        day = today()
        row = self.run("SELECT COUNT(*), COALESCE(SUM(CASE WHEN joined = ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN last_day = ? THEN 1 ELSE 0 END), 0),"
                       " COALESCE(SUM(CASE WHEN last_day = ? THEN used ELSE 0 END), 0),"
                       " COALESCE(SUM(total), 0) FROM users", day, day, day)[0]
        return dict(zip(('users', 'new', 'active', 'today', 'total'), map(int, row)))

    def get(self, name, default=''):
        rows = self.run("SELECT value FROM settings WHERE name = ?", name)
        return rows[0][0] if rows else default

    def put(self, name, value):
        self.run("INSERT INTO settings (name, value) VALUES (?, ?)"
                 " ON CONFLICT (name) DO UPDATE SET value = excluded.value", name, value)
