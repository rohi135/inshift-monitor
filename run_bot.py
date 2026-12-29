#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ربات تلگرام برای GitHub Actions - اجرای یک‌باره
==================================================
این اسکریپت بعد از تموم شدن هر اجرای Shift Monitor اجرا می‌شه
(workflow_run) و:
  1. پیام‌های جدید تلگرام رو چک می‌کنه
  2. اگه کاربر توکن JWT فرستاده باشه، اون رو به‌عنوان GitHub Secret ذخیره می‌کنه
  3. با دستور متنی /days می‌شه روزهای شیفت رو عوض کرد:
     - /days → نمایش روزهای فعلی + راهنما
     - /days شنبه,دوشنبه,جمعه → ثبت روزهای جدید
       (فارسی / انگلیسی / عددی، با کامای , یا ،)
     - /days همه → همه روزهای هفته
     ربات موقع اجرای بعدی خودش پیام‌ها رو پردازش می‌کنه، اگه
     روزها تغییر کرده باشن در repo variable «FILTER_TARGET_WEEKDAYS»
     ثبت می‌کنه و پیام تایید می‌فرسته. اجرای بعدی مانیتور
     (حدود نیم ساعت بعد) روزهای جدید رو اعمال می‌کنه.

     ★ چرا دستور متنی و نه دکمه شیشه‌ای؟
       دکمه‌های تلگرام (callback) وقتی جواب می‌دن که یه پروسه‌ی
       زنده به callback گوش بده. این ربات فقط چند ثانیه بعد از
       هر چرخه‌ی مانیتور در حال اجراست؛ بین اجراها هیچی «گوش
       نمی‌ده» و دکمه‌ها مرده‌ی بی‌جواب می‌شن. پیام متنی تو
       صف تلگرام می‌مونه و اجرای بعدی ربات پردازشش می‌کنه —
       همون الگویی که برای فرستادن توکن JWT کار می‌کنه.

  4. اگه کاربر روی دکمه‌های قدیمی (منوی قبلی) بزنه، موقع اجرای
     بعدی ربات یه پیام راهنمای مهاجرت می‌فرسته.

نیازها:
  - GH_PAT secret: Personal Access Token با scope `repo`
  - TELEGRAM_BOT_TOKEN secret
  - TELEGRAM_CHAT_ID secret

نحوه کار:
  - offset در bot_state.json ذخیره می‌شه تا پیام‌های قبلی دوباره پردازش نشن
  - توکن با libsodium encrypt می‌شه قبل از ارسال به GitHub API
"""

import os
import sys
import json
import base64
import logging
import requests
from pathlib import Path
from datetime import datetime, timezone, timedelta

# ============================================================
# لاگ
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# ============================================================
# مسیرها
# ============================================================
SCRIPT_DIR = Path(__file__).resolve().parent
STATE_PATH = SCRIPT_DIR / "state.json"
BOT_STATE_PATH = SCRIPT_DIR / "bot_state.json"

# ============================================================
# تنظیمات از env
# ============================================================
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '')
GH_PAT = os.getenv('GH_PAT', '')
GH_REPO = os.getenv('GITHUB_REPOSITORY', '')  # auto-set by GitHub Actions
SECRET_NAME = os.getenv('SECRET_NAME', 'INSHIFT_TOKEN')  # GitHub secret name (not visible in code)

# ============================================================
# روزهای هفته - برای انتخاب روزهای شیفت
# ============================================================
# عدد = weekday() پایتون (0=دوشنبه ... 6=یکشنبه)
# value = (اسم فارسی, اسم انگلیسی برای ذخیره در repo variable)
WEEKDAYS = {
    5: ('شنبه', 'saturday'),
    6: ('یکشنبه', 'sunday'),
    0: ('دوشنبه', 'monday'),
    1: ('سه‌شنبه', 'tuesday'),
    2: ('چهارشنبه', 'wednesday'),
    3: ('پنج‌شنبه', 'thursday'),
    4: ('جمعه', 'friday'),
}
# ترتیب نمایش = هفته ایرانی (شنبه تا جمعه)
WEEKDAY_DISPLAY_ORDER = [5, 6, 0, 1, 2, 3, 4]
# کوتاه‌های انگلیسی و املاهای جایگزین فارسی
SHORT_EN = {'sat': 5, 'sun': 6, 'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4}
FA_ALIASES = {'پنجشنبه': 3, 'چارشنبه': 2}
# نام repo variable که monitor.yml هر بار ازش می‌خونه
WEEKDAY_VAR_NAME = 'FILTER_TARGET_WEEKDAYS'

# ============================================================
# ایمپورت کمکی
# ============================================================
sys.path.insert(0, str(SCRIPT_DIR))


def is_valid_jwt(token):
    if not token or '.' not in token:
        return False
    parts = token.split('.')
    if len(parts) != 3:
        return False
    try:
        payload_b64 = parts[1] + '=' * (4 - len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return 'user_id' in payload or 'expire_time' in payload
    except Exception:
        return False


# ============================================================
# مدیریت state بات
# ============================================================
def load_bot_state():
    if not BOT_STATE_PATH.exists():
        return {"offset": 0}
    try:
        with open(BOT_STATE_PATH, 'r') as f:
            return json.load(f)
    except Exception:
        return {"offset": 0}


def save_bot_state(state):
    with open(BOT_STATE_PATH, 'w') as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ============================================================
# توابع تلگرام
# ============================================================
def send_message(text, parse_mode='HTML'):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        'chat_id': TELEGRAM_CHAT_ID,
        'text': text,
        'parse_mode': parse_mode,
        'disable_web_page_preview': True
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception as e:
        logger.error(f"خطا در ارسال تلگرام: {e}")
        return False


def get_updates(offset=0):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {'offset': offset, 'timeout': 1, 'limit': 10}
    try:
        r = requests.get(url, params=params, timeout=5)
        if r.status_code == 200:
            return r.json().get('result', [])
        return []
    except Exception as e:
        logger.error(f"خطا در getUpdates: {e}")
        return []


def answer_callback(callback_id, text=''):
    """پاسخ به callback query (برای برداشتن حالت loading دکمه)."""
    if not TELEGRAM_BOT_TOKEN:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
    payload = {'callback_query_id': callback_id}
    if text:
        payload['text'] = text[:190]
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception as e:
        logger.error(f"خطا در answerCallbackQuery: {e}")
        return False


def edit_message(chat_id, message_id, text, reply_markup=None):
    """ویرایش پیام قبلی (برای منوهای قدیمی)."""
    if not TELEGRAM_BOT_TOKEN:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText"
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'text': text,
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
    }
    if reply_markup:
        payload['reply_markup'] = reply_markup
    try:
        r = requests.post(url, json=payload, timeout=10)
        # «message is not modified» خطای مهمی نیست
        if r.status_code == 400 and 'message is not modified' in r.text.lower():
            return True
        if r.status_code != 200:
            logger.warning(f"editMessageText: {r.status_code} - {r.text}")
        return r.status_code == 200
    except Exception as e:
        logger.error(f"خطا در editMessageText: {e}")
        return False


# ============================================================
# آپدیت GitHub Secret
# ============================================================
def update_github_secret(token_value):
    """
    آپدیت GitHub Secret با استفاده از PAT.

    نیاز به pynacl برای encryption داره.
    """
    if not GH_PAT or not GH_REPO:
        logger.error("GH_PAT یا GITHUB_REPOSITORY تنظیم نشده!")
        return False

    try:
        from nacl import public, encoding
    except ImportError:
        logger.error("pynacl نصب نیست! در requirements.txt باید باشه.")
        return False

    headers = {
        'Authorization': f'token {GH_PAT}',
        'Accept': 'application/vnd.github.v3+json'
    }

    # 1) گرفتن public key
    key_url = f"https://api.github.com/repos/{GH_REPO}/actions/secrets/public-key"
    try:
        r = requests.get(key_url, headers=headers, timeout=10)
        r.raise_for_status()
        key_data = r.json()
    except Exception as e:
        logger.error(f"خطا در گرفتن public key: {e}")
        return False

    # 2) Encrypt کردن secret
    try:
        public_key = public.PublicKey(
            key_data['key'].encode(),
            encoding.Base64Encoder()
        )
        sealed_box = public.SealedBox(public_key)
        encrypted = sealed_box.encrypt(token_value.encode())
        encrypted_b64 = base64.b64encode(encrypted).decode()
    except Exception as e:
        logger.error(f"خطا در encryption: {e}")
        return False

    # 3) آپدیت secret
    secret_url = f"https://api.github.com/repos/{GH_REPO}/actions/secrets/{SECRET_NAME}"
    data = {
        'encrypted_value': encrypted_b64,
        'key_id': key_data['key_id']
    }
    try:
        r = requests.put(secret_url, headers=headers, json=data, timeout=10)
        if r.status_code in (201, 204):
            return True
        logger.error(f"خطا در آپدیت secret: {r.status_code} - {r.text}")
        return False
    except Exception as e:
        logger.error(f"خطا در API call: {e}")
        return False


# ============================================================
# مدیریت repo variable روزهای شیفت (FILTER_TARGET_WEEKDAYS)
# ============================================================
def get_repo_variable(name):
    """خوندن مقدار یه repository variable از GitHub.

    Returns:
        - رشته‌ی مقدار (ممکنه خالی باشه = همه روزها)
        - None اگه variable وجود نداشته باشه یا خطای API رخ بده
    """
    if not GH_PAT or not GH_REPO:
        logger.error("GH_PAT یا GITHUB_REPOSITORY تنظیم نشده!")
        return None
    url = f"https://api.github.com/repos/{GH_REPO}/actions/variables/{name}"
    headers = {
        'Authorization': f'token {GH_PAT}',
        'Accept': 'application/vnd.github.v3+json'
    }
    try:
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            return r.json().get('value', '')
        if r.status_code == 404:
            return ''  # وجود نداره = خالی (معنی: همه روزها)
        logger.error(f"خطا در خوندن variable {name}: {r.status_code} - {r.text}")
        return None
    except Exception as e:
        logger.error(f"خطا در API call: {e}")
        return None


def set_repo_variable(name, value):
    """تنظیم repository variable.

    نکته: PUT روی variables گاهی با باگ 404 برمی‌گردونه
    (در حالی که DELETE و POST سالم هستن)؛ پس مسیر جایگزین:
    DELETE + POST create."""
    if not GH_PAT or not GH_REPO:
        logger.error("GH_PAT یا GITHUB_REPOSITORY تنظیم نشده!")
        return False
    headers = {
        'Authorization': f'token {GH_PAT}',
        'Accept': 'application/vnd.github.v3+json'
    }
    var_url = f"https://api.github.com/repos/{GH_REPO}/actions/variables/{name}"
    create_url = f"https://api.github.com/repos/{GH_REPO}/actions/variables"
    payload_create = {'name': name, 'value': value}
    payload_update = {'value': value}
    try:
        # 1) مسیر عادی: آپدیت با PUT
        r = requests.put(var_url, headers=headers, json=payload_update, timeout=10)
        if r.status_code == 204:
            return True

        # 2) PUT جواب نداد (مثل باگ 404) → حذف و ساخت دوباره
        r_del = requests.delete(var_url, headers=headers, timeout=10)
        # 204 = حذف شد | 404 = از اول وجود نداشت — هر دو اوکیه
        if r_del.status_code in (200, 204, 404):
            r2 = requests.post(create_url, headers=headers, json=payload_create, timeout=10)
            if r2.status_code == 201:
                return True
            # 409 = همزمانی/از قبل هست → یه بار دیگه PUT
            if r2.status_code == 409:
                r3 = requests.put(var_url, headers=headers, json=payload_update, timeout=10)
                if r3.status_code == 204:
                    return True
                logger.error(f"خطا در آپدیت مجدد variable {name}: {r3.status_code} - {r3.text}")
                return False
            logger.error(f"خطا در ساخت variable {name}: {r2.status_code} - {r2.text}")
            return False

        logger.error(f"خطا در آپدیت variable {name}: {r.status_code} - {r.text}")
        return False
    except Exception as e:
        logger.error(f"خطا در API call: {e}")
        return False


# ============================================================
# کمکی‌های روزهای هفته
# ============================================================
def parse_weekday_names(value_str):
    """تبدیل رشته روزها ('شنبه،دوشنبه' / 'monday,tuesday' / '0,1,4' / ترکیبی)
    به لیست اعداد 0-6. لیست خالی یعنی هیچ روز قابل تشخیصی نبود."""
    if not value_str:
        return []

    # کامای فارسی «،» و دیگر جداکننده‌ها → کامای انگلیسی
    s = str(value_str).replace('،', ',').replace('؛', ',').replace('؛', ',')

    name_to_num = {}
    for n, (fa, eng) in WEEKDAYS.items():
        name_to_num[eng] = n
        name_to_num[fa] = n
    name_to_num.update(SHORT_EN)
    name_to_num.update(FA_ALIASES)

    result = set()
    for part in s.split(','):
        p = part.strip().lower()
        # نرمال‌سازی حروف عربی → فارسی (ي → ی، ك → ک)
        p = p.replace('ي', 'ی').replace('ك', 'ک')
        if not p:
            continue
        if p in name_to_num:
            result.add(name_to_num[p])
        elif p.isdigit() and 0 <= int(p) <= 6:
            result.add(int(p))
    return sorted(result)


def weekday_numbers_to_var_value(numbers):
    """تبدیل لیست اعداد 0-6 به رشته‌ی variable مثل 'monday,tuesday,friday'."""
    return ','.join(WEEKDAYS[n][1] for n in sorted(numbers))


def format_selection_fa(numbers):
    """لیست اعداد روز → متن فارسی خوانا (به ترتیب هفته ایران)."""
    return '، '.join(WEEKDAYS[n][0] for n in WEEKDAY_DISPLAY_ORDER if n in numbers) or 'هیچ روزی'


def format_registered_fa(raw_value):
    """متن فارسی روزهای ثبت‌شده در variable (خالی = همه روزها)."""
    if raw_value is None:
        return 'نامشخص'
    parsed = parse_weekday_names(raw_value)
    if not parsed:
        return 'همه روزها'
    return '، '.join(WEEKDAYS[n][0] for n in WEEKDAY_DISPLAY_ORDER if n in parsed)


def valid_days_line():
    """سطر نام‌های مجاز روزها برای پیام راهنما."""
    return '، '.join(WEEKDAYS[n][0] for n in WEEKDAY_DISPLAY_ORDER)


# ============================================================
# متن‌های پیام‌های /days
# ============================================================
def days_info_text(current_fa):
    return (
        "📅 <b>روزهای شیفت</b>\n\n"
        f"روزهای ثبت‌شده فعلی: <b>{current_fa}</b>\n\n"
        "<b>برای تغییر، روزهای جدید رو همراه دستور بفرست:</b>\n"
        "<code>/days شنبه،دوشنبه،جمعه</code>\n"
        "<code>/days monday,tuesday,friday</code>\n"
        "<code>/days 0,1,4</code>\n"
        "<code>/days همه</code>  ← هر ۷ روز هفته\n\n"
        f"نام‌های مجاز: {valid_days_line()}\n"
        "(جداساز: کاما , یا ،)\n\n"
        "ℹ️ پیام‌هام وقتی پردازش می‌شن که اجرای بعدی‌ام باشه —"
        " بعد از هر چرخه‌ی مانیتور (حدود هر ۳۰ دقیقه) —"
        " و جواب رو همون موقع می‌گیری.\n"
        "بعد از ثبت، اجرای بعدی مانیتور روزهای جدید رو اعمال می‌کنه."
    )


def days_confirm_text(old_raw, new_days):
    old_fa = format_registered_fa(old_raw)
    new_fa = format_selection_fa(new_days)
    return (
        "✅ <b>روزهای شیفت آپدیت و ثبت شد!</b>\n\n"
        f"روزهای قبلی: {old_fa}\n"
        f"روزهای جدید: <b>{new_fa}</b>\n\n"
        "از اجرای بعدی مانیتور (حدود نیم ساعت دیگه)،\n"
        "شیفت‌ها فقط برای روزهای جدید چک می‌شن."
    )


def days_no_change_text(new_days):
    return (
        "ℹ️ <b>هیچ تغییری نبود.</b>\n\n"
        f"روزهای فعلی همون <b>{format_selection_fa(new_days)}</b> هستن"
        " — چیزی ثبت نشد."
    )


def days_invalid_text(args):
    return (
        "❌ <b>روزهای قابل تشخیص نبودن.</b>\n\n"
        f"دریافت شد: <code>{args[:120]}</code>\n\n"
        "فرمت درست:\n"
        "<code>/days شنبه،دوشنبه،جمعه</code>\n\n"
        f"نام‌های مجاز: {valid_days_line()}\n"
        "(یا معادل انگلیسی/عددی — جداساز: , یا ،)"
    )


def days_error_text():
    return (
        "❌ <b>خطا در ثبت روزهای شیفت!</b>\n\n"
        "repo variable آپدیت نشد. لاگ‌های GitHub Actions رو چک کن\n"
        "و دوباره دستور /days رو بفرست."
    )


# ============================================================
# دستور /days (متنی)
# ============================================================
def handle_days_command(args):
    """پردازش دستور متنی /days.

    args = رشته بعد از کلمه‌ی /days (ممکنه خالی باشه).

    جریان:
      1. /days بدون آرگومان → نمایش روزهای فعلی + راهنما
      2. /days <روزها> → parse و مقایسه با روزهای ثبت‌شده:
         - عوض نشده → پیام «هیچ تغییری نبود»
         - عوض شده → ثبت در repo variable + پیام تایید (قبل/بعد)
    """
    logger.info(f"📅 دستور /days (args: {args!r})")

    old_raw = get_repo_variable(WEEKDAY_VAR_NAME)

    # ---- 1) بدون آرگومان: نمایش وضعیت فعلی ----
    if not args:
        current_fa = format_registered_fa(old_raw)
        send_message(days_info_text(current_fa))
        return

    # ---- 2) «همه» → هر ۷ روز هفته ----
    a = args.strip().lower()
    # نرمال‌سازی حروف عربی برای «همه»
    a_norm = a.replace('ي', 'ی').replace('ك', 'ک')
    if a in ('all', 'everyday') or a_norm in ('همه', 'همه روزها', 'هر روز'):
        new_days = set(WEEKDAYS.keys())
    else:
        new_days = set(parse_weekday_names(args))
        if not new_days:
            send_message(days_invalid_text(args))
            logger.warning(f"✗ روزهای نامعتبر: {args!r}")
            return

    # ---- 3) مقایسه با روزهای ثبت‌شده ----
    if old_raw is not None:
        old_days = parse_weekday_names(old_raw)
        # variable خالی در مانیتور یعنی همه روزها
        old_set = set(old_days) if old_days else set(WEEKDAYS.keys())
        if old_set == new_days:
            send_message(days_no_change_text(new_days))
            logger.info(f"ℹ️ روزها عوض نشده بودن: {sorted(new_days)}")
            return

    # ---- 4) ثبت روزهای جدید ----
    new_value = weekday_numbers_to_var_value(new_days)
    if set_repo_variable(WEEKDAY_VAR_NAME, new_value):
        send_message(days_confirm_text(old_raw, new_days))
        logger.info(f"✓ روزهای شیفت ثبت شد: {new_value} (قبلاً: {old_raw or 'خالی'})")
    else:
        send_message(days_error_text())


# ============================================================
# callback های قدیمی (منوی دکمه‌ای نسخه قبل)
# ============================================================
LEGACY_MENU_TEXT = (
    "⚠️ <b>منوی دکمه‌ای قدیمی</b>\n\n"
    "این منو دیگه استفاده نمی‌شه — دکمه‌ها فقط وقتی جواب می‌دن که"
    " ربات در حال اجرا باشه، ولی من فقط بعد از هر چرخه‌ی مانیتور"
    " (هر ~۳۰ دقیقه) چند ثانیه اجرا می‌شم.\n\n"
    "برای انتخاب روزهای شیفت، <b>دستور متنی</b> بفرست:\n"
    "<code>/days شنبه،دوشنبه،جمعه</code>\n\n"
    "راهنمای کامل: /days"
)


def handle_callback_query(update, state):
    """پردازش callback از منوی دکمه‌ای قدیمی → پیام مهاجرت به دستور متنی."""
    cb = update['callback_query']
    cb_id = cb.get('id', '')
    msg = cb.get('message') or {}
    chat_id = str(msg.get('chat', {}).get('id', ''))
    message_id = msg.get('message_id')
    data = cb.get('data', '') or ''

    # فقط کاربر مجاز
    if chat_id != str(TELEGRAM_CHAT_ID):
        logger.warning(f"callback از چت غیرمجاز: {chat_id}")
        answer_callback(cb_id)
        return

    logger.info(f"🔘 callback (منوی قدیمی): {data}")

    # پاک‌سازی state قدیمی منوی دکمه‌ای (اگه باشه)
    if 'days_selection' in state:
        state.pop('days_selection', None)
        save_bot_state(state)

    answer_callback(cb_id, 'دکمه‌ها فقط موقع اجرای ربات جواب می‌دن — از /days متنی استفاده کن')
    ok = edit_message(chat_id, message_id, LEGACY_MENU_TEXT)
    if not ok:
        # اگه منوی قدیمی قابل ویرایش نبود، پیام جداگانه بفرست
        send_message(LEGACY_MENU_TEXT)


# ============================================================
# پردازش یک update تلگرام (پیام)
# ============================================================
def extract_command(text):
    """جداسازی اسم دستور و آرگومان‌ها.

    مثال‌ها:
      '/days شنبه،دوشنبه'      → ('/days', 'شنبه،دوشنبه')
      '/days@my_bot شنبه'      → ('/days', 'شنبه')   (در گروه‌ها)
      '/help'                   → ('/help', '')
    """
    parts = text.split(maxsplit=1)
    if not parts:
        return '', ''
    cmd = parts[0].split('@')[0]
    args = parts[1].strip() if len(parts) > 1 else ''
    return cmd, args


def get_registered_days_for_status():
    """روزهای ثبت‌شده فعلی برای نمایش در /status."""
    raw = get_repo_variable(WEEKDAY_VAR_NAME)
    return format_registered_fa(raw)


def handle_update(update, state):
    """پردازش یک update: اول callback (دکمه‌های قدیمی) بعد پیام متنی."""
    # دکمه‌های منوی قدیمی
    if 'callback_query' in update:
        handle_callback_query(update, state)
        return

    if 'message' not in update:
        return

    msg = update['message']
    chat_id = str(msg.get('chat', {}).get('id', ''))
    text = msg.get('text', '').strip()

    # فقط کاربر مجاز
    if chat_id != str(TELEGRAM_CHAT_ID):
        logger.warning(f"چت غیرمجاز: {chat_id}")
        return

    # پیام متنی نیست (عکس و…) → نادیده بگیر
    if not text:
        return

    cmd, args = extract_command(text)

    # دستورات
    if cmd == '/start':
        send_message(
            "👋 سلام!\n\n"
            "من ربات مانیتور شیفت هستم.\n"
            "هر زمان توکن منقضی شد، فقط بفرستش برام.\n\n"
            "📖 /help - راهنما\n"
            "📊 /status - وضعیت توکن\n"
            "📅 /days - روزهای شیفت"
        )

    elif cmd == '/help':
        send_message(
            "📖 <b>راهنما</b>\n\n"
            "<b>📅 روزهای شیفت (/days)</b>\n"
            "روزهایی که ربات برات شیفت برداره رو خودت انتخاب کن:\n"
            "• <code>/days</code> → دیدن روزهای فعلی و راهنما\n"
            "• <code>/days شنبه،دوشنبه،جمعه</code> → ثبت روزهای جدید\n"
            "• <code>/days همه</code> → هر ۷ روز هفته\n\n"
            "روزهای جدید موقع اجرای بعدی‌ام ثبت می‌شن و اجرای بعدی"
            " مانیتور (هر ~۳۰ دقیقه) اعمالشون می‌کنه.\n\n"
            "<b>🔑 چطور توکن جدید بگیرم؟</b>\n"
            "1. با مرورگر Kiwi وارد shift-portal.example.com شو\n"
            "2. لاگین کن و برو به صفحه Jobs\n"
            "3. منوی Kiwi → Developer Tools\n"
            "4. تب Network → Fetch/XHR\n"
            "5. صفحه رو رفرش کن\n"
            "6. روی درخواست <code>jobs?page=1</code> کلیک کن\n"
            "7. تب Headers → Request Headers\n"
            "8. مقدار <code>Authorization</code> رو کپی کن\n"
            "9. همینجا بفرست برام\n\n"
            "توکن خودکار در GitHub Secrets ذخیره می‌شه.\n\n"
            "📌 <b>نکته:</b> من فقط بعد از هر چرخه‌ی مانیتور اجرا می‌شم"
            " (هر ~۳۰ دقیقه)؛ پس جواب پیام‌هام با تأخیر می‌رسه."
            " برای همین تعامل با من با پیام متنی کار می‌کنه، نه دکمه.",
            parse_mode='HTML'
        )

    elif cmd == '/status':
        # بررسی توکن فعلی
        current_token = os.getenv('PORTAL_TOKEN', '')
        if current_token and is_valid_jwt(current_token):
            try:
                parts = current_token.split('.')
                payload_b64 = parts[1] + '=' * (4 - len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                expire = payload.get('expire_time', 0)
                user_id = payload.get('user_id', '?')
                now = int(datetime.now().timestamp())
                days_left = max(0, (expire - now) // 86400)
                status = "✅ معتبر" if days_left > 0 else "❌ منقضی"
                send_message(
                    f"📊 <b>وضعیت توکن</b>\n\n"
                    f"وضعیت: {status}\n"
                    f"User ID: <code>{user_id}</code>\n"
                    f"روزهای باقی‌مانده: <b>{days_left}</b> روز\n\n"
                    f"📅 روزهای شیفت: <b>{get_registered_days_for_status()}</b>\n"
                    f"برای تغییر روزها: /days",
                    parse_mode='HTML'
                )
            except Exception as e:
                send_message(f"⚠️ خطا: {e}")
        else:
            send_message("❌ توکن معتبر نیست یا تنظیم نشده.")

    elif cmd == '/days':
        # ★ دستور متنی انتخاب روزهای شیفت
        handle_days_command(args)

    elif cmd.startswith('/'):
        send_message("دستور ناشناخته. /help رو بزن.")

    else:
        # احتمالاً توکن جدید
        token = text
        # پاک کردن پیشوند
        if token.lower().startswith('authorization:'):
            token = token.split(':', 1)[1].strip()
        if token.lower().startswith('bearer '):
            token = token[7:].strip()

        if is_valid_jwt(token):
            # آپدیت GitHub Secret
            if GH_PAT and GH_REPO:
                send_message("⏳ در حال ذخیره توکن در GitHub Secrets...")
                if update_github_secret(token):
                    # پاک کردن warning flags چون توکن جدید داد
                    state['sent_warnings'] = {}
                    save_bot_state(state)

                    send_message(
                        "✅ <b>توکن با موفقیت در GitHub Secrets ذخیره شد!</b>\n\n"
                        "از اجرای بعدی monitor، از توکن جدید استفاده می‌شه.\n"
                        "🔍 چک شیفت‌ها ادامه پیدا می‌کنه.",
                        parse_mode='HTML'
                    )
                    logger.info("✓ توکن در GitHub Secret ذخیره شد. warning flags پاک شد.")
                else:
                    send_message(
                        "❌ خطا در ذخیره توکن. لاگ‌های GitHub Actions رو چک کن."
                    )
            else:
                # اگه PAT نبود، توکن رو در فایل ذخیره کن (برای تست محلی)
                with open('token.txt', 'w') as f:
                    f.write(token)
                send_message(
                    "✅ توکن در فایل ذخیره شد. (در GitHub Actions، باید GH_PAT تنظیم بشه تا به‌صورت secret ذخیره بشه.)"
                )
        else:
            send_message(
                "❌ <b>این یه JWT معتبر نیست.</b>\n\n"
                "مطمئن شو که:\n"
                "• کل مقدار Authorization رو کپی کردی\n"
                "• سه قسمت با نقطه جدا شده\n\n"
                "برای راهنمایی: /help",
                parse_mode='HTML'
            )


# ============================================================
# تابع اصلی
# ============================================================
def main():
    logger.info(f"🤖 Telegram Bot run - {datetime.now(TEHRAN_TZ).strftime('%Y-%m-%d %H:%M:%S')}")

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("تلگرام تنظیم نشده!")
        return

    state = load_bot_state()

    # پاک‌سازی state قدیمی منوی دکمه‌ای (نسخه قبل)
    if 'days_selection' in state:
        state.pop('days_selection', None)
        save_bot_state(state)
        logger.info("✓ state قدیمی منوی دکمه‌ای پاک شد.")

    # ============================================================
    # چک انقضای توکن
    # ============================================================
    # این بخش به‌صورت جداگانه چک می‌کنه که آیا توکن منقضی شده یا نزدیک انقضا
    # تا کاربر سریع خبردار بشه (بدون صبر کردن برای اجرای monitor)
    sent_warnings = state.get('sent_warnings', {})
    current_token = os.getenv('PORTAL_TOKEN', '')

    if current_token:
        # ایمپورت محلی برای جلوگیری از circular import
        sys.path.insert(0, str(SCRIPT_DIR))
        from shift_monitor import TokenManager

        hours_left = TokenManager.hours_until_expiry(current_token)
        logger.info(f"⏰ ساعت‌های باقی‌مانده تا انقضای توکن: {hours_left}")

        if hours_left < 0:
            # توکن منقضی شده - اگه قبلاً اخطار_EXPIRED نفرستاده بودیم، بفرست
            if not sent_warnings.get('expired'):
                send_message(
                    "🚨 <b>توکن شما منقضی شده!</b>\n\n"
                    "اسکریپت دیگه نمی‌تونه شیفت‌ها رو چک کنه.\n"
                    "همین الان یه توکن جدید بگیر و بفرست برام:\n\n"
                    "1. با Kiwi Browser وارد shift-portal.example.com شو\n"
                    "2. لاگین کن و برو به صفحه Jobs\n"
                    "3. F12 → Network → jobs?page=1 → Headers\n"
                    "4. مقدار Authorization رو کپی کن\n"
                    "5. همینجا بفرست برام",
                    parse_mode='HTML'
                )
                sent_warnings['expired'] = True
                # وقتی توکن جدید داد، این flag پاک می‌شه (در بخش دریافت توکن)
                logger.info("🚨 پیام انقضای توکن ارسال شد.")
            else:
                logger.info("ℹ️ پیام انقضا قبلاً ارسال شده، skip.")

        elif hours_left < 24:
            # کمتر از ۲۴ ساعت - اخطار زودهنگام (فقط یه بار)
            warning_key = f'warn_{hours_left // 6}'  # هر ۶ ساعت یه اخطار
            if not sent_warnings.get(warning_key):
                send_message(
                    f"⚠️ <b>توکن شما کمتر از ۲۴ ساعت اعتبار داره!</b>\n\n"
                    f"⏰ زمان باقی‌مانده: <b>{hours_left} ساعت</b>\n\n"
                    f"بهتره زودتر توکن جدید بگیری و بفرستی.\n"
                    f"برای راهنما: /help",
                    parse_mode='HTML'
                )
                sent_warnings[warning_key] = True
                # پاک کردن flag انقضا اگه توکن تازه آپدیت شده
                sent_warnings.pop('expired', None)
                logger.info(f"⚠️ اخطار زودهنگام ارسال شد ({hours_left} ساعت).")
            else:
                logger.info(f"ℹ️ اخطار {hours_left} ساعت قبلاً ارسال شده.")

        else:
            # توکن سالمه - پاک کردن همه warning flags
            if sent_warnings:
                logger.info("✓ توکن سالمه. پاک کردن warning flags.")
                sent_warnings.clear()

        state['sent_warnings'] = sent_warnings

    # ذخیره state قبل از ادامه (برای حفظ warning flags)
    save_bot_state(state)

    # ============================================================
    # چک پیام‌ها و دکمه‌های تلگرام
    # ============================================================
    # ★ همه آپدیت‌های انباشته پردازش می‌شن (نه فقط ۱۰ تای اول)
    # تا تغییرات روزها در همون اجرا کامل اعمال بشن
    offset = state.get('offset', 0)
    total_updates = 0

    while True:
        updates = get_updates(offset)
        if not updates:
            break

        total_updates += len(updates)
        logger.info(f"📥 {len(updates)} پیام/دکمه جدید (مجموع {total_updates}).")

        for update in updates:
            offset = update['update_id'] + 1
            try:
                handle_update(update, state)
            except Exception as e:
                logger.error(f"خطا در پردازش update: {e}")

        # محدودیت ایمنی: انباشتگی خیلی زیاد
        if total_updates >= 100:
            logger.warning("⚠️ آپدیت‌های انباشته زیاد — بقیه در اجرای بعدی.")
            break

    if total_updates == 0:
        logger.info("📥 پیام/دکمه جدیدی نیست.")

    # ذخیره offset
    state['offset'] = offset
    save_bot_state(state)
    logger.info(f"✓ offset آپدیت شد: {offset}")


if __name__ == '__main__':
    main()
