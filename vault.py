"""تشفير الخزنة، والحاسبة اللي بتخبيها.

كل خزنة ليها مفتاح عشوائي، والمفتاح نفسه مقفول بالرقم السري. من غير الرقم محدش يقدر يفتح الملفات،
ولا اللي معاه قاعدة البيانات. واللي يفعّل الاسترجاع، بنحفظله نسخة من المفتاح مقفولة بسر السيرفر.
"""
import ast
import hashlib
import hmac
import json
import operator
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _lock(pin, salt):
    return hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def wrap(pin, key):
    """يقفل مفتاح الخزنة بالرقم السري."""
    salt, nonce = os.urandom(16), os.urandom(12)
    return (salt + nonce + AESGCM(_lock(pin, salt)).encrypt(nonce, key, b'vault-key')).hex()


def unwrap(pin, wrapped):
    """يرجّع المفتاح، أو None لو الرقم غلط."""
    raw = bytes.fromhex(wrapped)
    try:
        return AESGCM(_lock(pin, raw[:16])).decrypt(raw[16:28], raw[28:], b'vault-key')
    except InvalidTag:
        return None


# ---------- استرجاع الرقم السري (اختياري) ----------
SECRET = os.environ.get('VAULT_SECRET', '').strip()     # بيتولّد لوحده في Render، ومش في الكود ولا في قاعدة البيانات


def _server(purpose, uid):
    return hmac.new(SECRET.encode(), f'{purpose}:{uid}'.encode(), hashlib.sha256).digest()


def keep_spare(uid, key):
    """نسخة من مفتاح الخزنة مقفولة بسر السيرفر، للي اختار الاسترجاع بس."""
    nonce = os.urandom(12)
    return (nonce + AESGCM(_server('key', uid)).encrypt(nonce, key, b'vault-spare')).hex()


def use_spare(uid, spare):
    raw = bytes.fromhex(spare)
    try:
        return AESGCM(_server('key', uid)).decrypt(raw[:12], raw[12:], b'vault-spare')
    except InvalidTag:
        return None


def lock_text(purpose, text):
    """نص مقفول بسر السيرفر، زي باسورد صندوق الإيميلات."""
    nonce = os.urandom(12)
    return (nonce + AESGCM(_server(purpose, 0)).encrypt(nonce, text.encode(), purpose.encode())).hex()


def open_text(purpose, locked):
    raw = bytes.fromhex(locked)
    try:
        return AESGCM(_server(purpose, 0)).decrypt(raw[:12], raw[12:], purpose.encode()).decode()
    except InvalidTag:
        return None


def phone_mark(uid, number):
    """بصمة الرقم، عشان نقارن بيها من غير ما نحفظ الرقم نفسه."""
    return hmac.new(_server('phone', uid), number.encode(), hashlib.sha256).hexdigest()


def word_mark(uid, word):
    """بصمة كلمة الأمان. الحروف المتشابهة والمسافات مش بتفرق."""
    word = re.sub(r'[\u064b-\u0652\u0640\s]', '', word.lower())
    word = word.translate(str.maketrans('أإآةى', 'اااهي'))
    return hashlib.scrypt(word.encode(), salt=_server('word', uid), n=2 ** 14, r=8, p=1, dklen=32).hex()


def same(one, two):
    return hmac.compare_digest(one.encode(), two.encode())


def seal(key, info, data):
    head, nonce = json.dumps(info, ensure_ascii=False).encode(), os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, len(head).to_bytes(4, 'big') + head + data, b'vault-file')


def unseal(key, blob):
    plain = AESGCM(key).decrypt(blob[:12], blob[12:], b'vault-file')
    size = int.from_bytes(plain[:4], 'big')
    return json.loads(plain[4:4 + size]), plain[4 + size:]


# ---------- الحاسبة ----------
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}


def digits(text):
    return ''.join(str(int(c)) if c.isdecimal() else c for c in text)


def _value(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
        return OPS[type(node.op)](_value(node.operand))
    if isinstance(node, ast.BinOp):
        left, right = _value(node.left), _value(node.right)
        if isinstance(node.op, ast.Pow):
            if abs(left) > 1e6 or abs(right) > 64:
                raise ValueError
            return left ** right
        return OPS[type(node.op)](left, right)
    raise ValueError


def calculate(text):
    """يرجّع الناتج كنص، أو None لو مش عملية حسابية."""
    text = digits(text).strip().rstrip('=').strip()
    text = text.replace('×', '*').replace('÷', '/').replace('−', '-').replace('^', '**').replace('٫', '.').replace('٬', '')
    text = re.sub(r'(?<=\d),(?=\d{3}\b)', '', text)
    text = re.sub(r'(\d+(?:\.\d+)?)\s*%(?!\s*[\d(])', r'(\1/100)', text)
    text = re.sub(r'\b0+(?=\d)', '', text)
    if not text or len(text) > 120 or not re.fullmatch(r'[\d\s.+\-*/%()]+', text):
        return None
    try:
        value = _value(ast.parse(text, mode='eval').body)
        if isinstance(value, complex) or abs(value) > 1e60:
            return None
        value = int(value) if float(value).is_integer() and abs(value) < 1e15 else value
        return f'{value:,}' if isinstance(value, int) else f'{value:,.10g}'
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError, KeyError, TypeError, RecursionError, MemoryError):
        return None
