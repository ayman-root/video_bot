"""فحص رقم تليفون: صحيح ولا لأ، البلد، النوع، والشركة. من غير أي بيانات عن صاحب الرقم.

python phone.py   بيجهّز ملف البيانات الصغير وقت بناء السيرفر (عشان الرام)
"""
import json
import os

import phonenumbers
from phonenumbers import PhoneNumberFormat, PhoneNumberType

import texts as T

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'phone_data.json')
HOME = ('EG', 'SA', 'YE', 'AE', 'KW', 'QA', 'BH', 'OM', 'JO', 'IQ', 'SD', 'LY', 'MA', 'DZ', 'TN', 'SY', 'LB', 'PS')
data = None


def build():
    from phonenumbers.carrierdata import CARRIER_DATA
    from phonenumbers.geodata.locale import LOCALE_DATA
    countries = {code: names.get('ar') or names.get('en') for code, names in LOCALE_DATA.items()}
    carriers = {prefix: names.get('ar') or names.get('en') for prefix, names in CARRIER_DATA.items()}
    with open(FILE, 'w', encoding='utf-8') as f:
        json.dump({'countries': countries, 'carriers': {k: v for k, v in carriers.items() if v}}, f, ensure_ascii=False)


def load():
    global data
    if data is None:
        try:
            with open(FILE, encoding='utf-8') as f:
                data = json.load(f)
        except OSError:
            data = {'countries': {}, 'carriers': {}}
    return data


def parse(text):
    """يفهم الرقم الدولي، والمحلي للدول العربية (مصر والسعودية الأول)."""
    text = ''.join(str(int(c)) if c.isdecimal() else c for c in text).strip()
    if text.startswith('00'):
        text = '+' + text[2:]
    digits = ''.join(c for c in text if c.isdigit())
    tries = [(text, None)] if text.startswith('+') else [(text, r) for r in HOME] + [('+' + digits, None)]
    mobile = (PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE)
    valid = []
    for value, region in tries:
        try:
            number = phonenumbers.parse(value, region)
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_valid_number(number):
            valid.append(number)
    return next((n for n in valid if phonenumbers.number_type(n) in mobile), valid[0] if valid else None)


def check(text):
    """يرجّع بيانات الرقم، أو None لو مش صحيح."""
    number = parse(text)
    if number is None:
        return None
    known = load()
    region = phonenumbers.region_code_for_number(number) or ''
    full = phonenumbers.format_number(number, PhoneNumberFormat.E164)
    kind = phonenumbers.number_type(number)
    carrier = ''
    if kind in (PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE):
        carrier = next((known['carriers'][full[1:n]] for n in range(len(full), 2, -1) if full[1:n] in known['carriers']), '')
    flag = ''.join(chr(0x1F1E6 + ord(c) - 65) for c in region) if len(region) == 2 and region.isalpha() else '🌍'
    return {
        'full': full,
        'international': phonenumbers.format_number(number, PhoneNumberFormat.INTERNATIONAL),
        'local': phonenumbers.format_number(number, PhoneNumberFormat.NATIONAL),
        'country': f"{flag} {known['countries'].get(region) or region or '—'}",
        'kind': {PhoneNumberType.MOBILE: T.PHONE_MOBILE, PhoneNumberType.FIXED_LINE: T.PHONE_FIXED,
                 PhoneNumberType.FIXED_LINE_OR_MOBILE: T.PHONE_EITHER, PhoneNumberType.TOLL_FREE: T.PHONE_FREE,
                 PhoneNumberType.VOIP: T.PHONE_VOIP}.get(kind, T.PHONE_OTHER),
        'carrier': carrier or T.PHONE_UNKNOWN,
        'mobile': kind != PhoneNumberType.FIXED_LINE and kind != PhoneNumberType.TOLL_FREE,
    }


if __name__ == '__main__':
    build()
    assert check('01012345678') and check('0551234567')['full'] == '+966551234567'
    print("بيانات الأرقام جاهزة")
