#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ربات تلگرام برای GitHub Actions - اجرای یک‌باره
==================================================
این اسکریپت بعد از تموم شدن هر اجرای Shift Monitor اجرا می‌شه
(workflow_run) و:
  1. پیام‌ها و دکمه‌های جدید تلگرام رو چک می‌کنه
  2. اگه کاربر توکن JWT فرستاده باشه، اون رو به‌عنوان GitHub Secret ذخیره می‌کنه
  3. با دستور /days می‌شه روزهای شیفت رو انتخاب/تغییر داد:
     - روزها با کیبورد شیشه‌ای ✅/⬜ انتخاب می‌شن
     - بعد از «ثبت نهایی»، روزهای جدید در repo variable
       «FILTER_TARGET_WEEKDAYS» ثبت می‌شن
     - اجرای بعدی مانیتور (حدود نیم ساعت بعد) روزهای جدید رو چک می‌کنه
  4. پیام تایید به کاربر می‌فرسته

نیازها:
  - GH_PAT secret: Personal Access Token با scope `repo`
  - TELEGRAM_BOT_TOKEN secret
  - TELEGRAM_CHAT_ID secret

نحوه کار:
  - offset در bot_state.json ذخیره می‌شه تا پیام‌های قبلی دوباره پردازش نشن
  - روزهای در حال ویرایش هم در bot_state.json (days_selection) ذخیره می‌شن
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
    """ویرایش پیام قبلی (برای آپدیت کیبورد انتخاب روزها)."""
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
        # «message is not modified» خطای مهمی نیست (کیبورد عوض نشده)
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
    """تبدیل مقدار variable (مثل 'monday,tuesday,friday' یا '0,1,4' یا فارسی)
    به لیست اعداد 0-6. لیست خالی یعنی همه روزها."""
    name_to_num = {eng: n for n, (fa, eng) in WEEKDAYS.items()}
    name_to_num.update({fa: n for n, (fa, eng) in WEEKDAYS.items()})
    result = set()
    for part in (value_str or '').split(','):
        p = part.strip().lower()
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


def get_current_selection(state):
    """روزهای در حال ویرایش (days_selection داخل state).

    اگه وجود نداشت، از repo variable ثبت‌شده در GitHub خونده می‌شه.
    مقدار خالی/غیرقابل‌خوندن = همه روزها."""
    sel = state.get('days_selection')
    if isinstance(sel, list):
        parsed = set()
        for n in sel:
            try:
                v = int(n)
            except (TypeError, ValueError):
                continue
            if 0 <= v <= 6:
                parsed.add(v)
        return parsed

    # fallback: خوندن از repo variable (خالی = همه روزها)
    raw = get_repo_variable(WEEKDAY_VAR_NAME)
    if raw is None or not raw.strip():
        return set(WEEKDAYS.keys())
    parsed = parse_weekday_names(raw)
    return set(parsed) if parsed else set(WEEKDAYS.keys())


def build_days_keyboard(selected):
    """ساخت کیبورد شیشه‌ای انتخاب روزها. selected = مجموعه اعداد 0-6."""
    kb = []
    row = []
    for n in WEEKDAY_DISPLAY_ORDER:
        fa = WEEKDAYS[n][0]
        mark = '✅' if n in selected else '⬜'
        row.append({'text': f'{mark} {fa}', 'callback_data': f'day:{n}'})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([{'text': '💾 ثبت نهایی', 'callback_data': 'days_save'}])
    kb.append([
        {'text': '✅ انتخاب همه', 'callback_data': 'days_all'},
        {'text': '❌ انصراف', 'callback_data': 'days_cancel'},
    ])
    return {'inline_keyboard': kb}


def days_menu_text(selected):
    """متن پیام منوی انتخاب روزها."""
    return (
        "📅 <b>روزهای شیفت</b>\n\n"
        "روزهایی که می‌خوای ربات برات شیفت برداره رو با لمس دکمه‌ها انتخاب کن.\n"
        "✅ = انتخاب‌شده | ⬜ = غیرفعال\n\n"
        f"روزهای انتخاب‌شده: <b>{format_selection_fa(selected)}</b>\n\n"
        "بعد از اتمام انتخاب، <b>💾 ثبت نهایی</b> رو بزن.\n"
        "⚠️ بعد از ثبت، از اجرای بعدی مانیتور (حدود نیم ساعت دیگه)\n"
        "روزهای جدید اعمال می‌شن."
    )


def send_days_menu(selected):
    """ارسال منوی انتخاب روزها همراه کیبورد شیشه‌ای."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        'chat_id': TELEGRAM_CHAT_ID,
        'text': days_menu_text(selected),
        'parse_mode': 'HTML',
        'disable_web_page_preview': True,
        'reply_markup': build_days_keyboard(selected),
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception as e:
        logger.error(f"خطا در ارسال منوی روزها: {e}")
        return False


# ============================================================
# پردازش callback های کیبورد روزها
# ============================================================
def handle_callback_query(update, state):
    """پردازش دکمه‌های کیبورد انتخاب روزهای شیفت (callback_query)."""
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

    logger.info(f"🔘 callback: {data}")

    # ---- لمس یه روز: انتخاب / لغو انتخاب ----
    if data.startswith('day:'):
        try:
            n = int(data.split(':', 1)[1])
        except (TypeError, ValueError):
            answer_callback(cb_id, '⚠️ روز نامعتبر')
            return
        if n not in WEEKDAYS:
            answer_callback(cb_id, '⚠️ روز نامعتبر')
            return

        selected = get_current_selection(state)
        if n in selected:
            selected.discard(n)
            answer_callback(cb_id, f'⬜ {WEEKDAYS[n][0]} حذف شد')
        else:
            selected.add(n)
            answer_callback(cb_id, f'✅ {WEEKDAYS[n][0]} اضافه شد')

        state['days_selection'] = sorted(selected)
        save_bot_state(state)
        # آپدیت کیبورد روی همون پیام
        edit_message(chat_id, message_id, days_menu_text(selected), build_days_keyboard(selected))
        return

    # ---- انتخاب همه روزها ----
    if data == 'days_all':
        selected = set(WEEKDAYS.keys())
        state['days_selection'] = sorted(selected)
        save_bot_state(state)
        answer_callback(cb_id, '✅ همه روزها انتخاب شد')
        edit_message(chat_id, message_id, days_menu_text(selected), build_days_keyboard(selected))
        return

    # ---- ثبت نهایی ----
    if data == 'days_save':
        selected = get_current_selection(state)

        # حداقل یه روز باید انتخاب باشه (انتخاب خالی با فیلتر مانیتور سازگار نیست:
        # مقدار خالی در مانیتور یعنی «همه روزها»، پس صفر روز معنی نداره)
        if not selected:
            answer_callback(cb_id, '⚠️ حداقل یه روز باید انتخاب بشه!')
            edit_message(chat_id, message_id, days_menu_text(selected), build_days_keyboard(selected))
            return

        # روزهای فعلیِ ثبت‌شده رو بخون
        old_raw = get_repo_variable(WEEKDAY_VAR_NAME)
        if old_raw is None:
            old_set = None  # نامشخص (خطای API)
        else:
            old_days = parse_weekday_names(old_raw)
            # variable خالی در مانیتور یعنی همه روزها
            old_set = set(old_days) if old_days else set(WEEKDAYS.keys())

        # ★ چک اینکه تغییری نسبت به قبل بوده یا نه
        if old_set is not None and old_set == selected:
            state.pop('days_selection', None)
            save_bot_state(state)
            answer_callback(cb_id, 'هیچ تغییری نبود')
            edit_message(
                chat_id, message_id,
                f"📅 <b>روزهای شیفت</b>\n\n"
                f"روزهای فعلی: <b>{format_selection_fa(selected)}</b>\n\n"
                f"هیچ تغییری ثبت نشد — همون روزهای قبلی فعاله."
            )
            return

        # ★ تغییر کرده → ثبت روزهای جدید در repo variable
        new_value = weekday_numbers_to_var_value(selected)
        if set_repo_variable(WEEKDAY_VAR_NAME, new_value):
            state.pop('days_selection', None)
            save_bot_state(state)
            answer_callback(cb_id, '✅ ثبت شد')
            edit_message(
                chat_id, message_id,
                f"📅 <b>روزهای شیفت ثبت شد</b>\n\n"
                f"روزهای جدید: <b>{format_selection_fa(selected)}</b>\n\n"
                f"از اجرای بعدی مانیتور (حدود نیم ساعت دیگه) اعمال می‌شن."
            )
            # پیام تایید جداگانه با قبل/بعد
            old_fa = format_registered_fa(old_raw)
            send_message(
                "✅ <b>روزهای شیفت آپدیت و ثبت شد!</b>\n\n"
                f"روزهای قبلی: {old_fa}\n"
                f"روزهای جدید: <b>{format_selection_fa(selected)}</b>\n\n"
                "از اجرای بعدی مانیتور (حدود نیم ساعت دیگه)،\n"
                "شیفت‌ها فقط برای روزهای جدید چک می‌شن.",
                parse_mode='HTML'
            )
            logger.info(f"✓ روزهای شیفت آپدیت شد: {new_value} (قبلاً: {old_raw or 'خالی'})")
        else:
            answer_callback(cb_id, '❌ خطا در ثبت!')
            send_message(
                "❌ <b>خطا در ثبت روزهای شیفت!</b>\n\n"
                "repo variable آپدیت نشد. لاگ‌های GitHub Actions رو چک کن.\n"
                "دوباره «💾 ثبت نهایی» رو بزن.",
                parse_mode='HTML'
            )
        return

    # ---- انصراف ----
    if data == 'days_cancel':
        state.pop('days_selection', None)
        save_bot_state(state)
        answer_callback(cb_id, 'انصراف ثبت شد')
        edit_message(
            chat_id, message_id,
            "❌ <b>تغییرات روزها انصراف خورد.</b>\n"
            "روزهای قبلی همون فعاله.\n\n"
            "برای شروع دوباره: /days"
        )
        return

    # callback ناشناخته
    answer_callback(cb_id)


# ============================================================
# پردازش یک update تلگرام (پیام)
# ============================================================
def handle_update(update, state):
    """پردازش یک update: اول callback (دکمه‌ها) بعد پیام متنی."""
    # دکمه‌های کیبورد روزها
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

    # دستورات
    if text == '/start':
        send_message(
            "👋 سلام!\n\n"
            "من ربات مانیتور شیفت هستم.\n"
            "هر زمان توکن منقضی شد، فقط بفرستش برام.\n\n"
            "📖 /help - راهنما\n"
            "📊 /status - وضعیت توکن\n"
            "📅 /days - انتخاب روزهای شیفت"
        )

    elif text == '/help':
        send_message(
            "📖 <b>راهنما</b>\n\n"
            "<b>📅 روزهای شیفت (/days)</b>\n"
            "روزهایی که ربات برات شیفت برداره رو خودت انتخاب کن:\n"
            "1. دستور <code>/days</code> رو بفرست\n"
            "2. روی روزها بزن تا ✅ / ⬜ بشن\n"
            "3. «💾 ثبت نهایی» رو بزن\n\n"
            "روزهای جدید در repo variable ذخیره می‌شه و\n"
            "از اجرای بعدی مانیتور (هر نیم ساعت) اعمال می‌شه.\n\n"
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
            "توکن خودکار در GitHub Secrets ذخیره می‌شه.",
            parse_mode='HTML'
        )

    elif text == '/status':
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

    elif text.split('@')[0] == '/days':
        # ★ منوی انتخاب روزهای شیفت
        selected = get_current_selection(state)
        state['days_selection'] = sorted(selected)
        save_bot_state(state)
        send_days_menu(selected)
        logger.info(f"📅 منوی روزها ارسال شد. انتخاب فعلی: {sorted(selected)}")

    elif text.startswith('/'):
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


def get_registered_days_for_status():
    """روزهای ثبت‌شده فعلی برای نمایش در /status."""
    raw = get_repo_variable(WEEKDAY_VAR_NAME)
    return format_registered_fa(raw)


# ============================================================
# تابع اصلی
# ============================================================
def main():
    logger.info(f"🤖 Telegram Bot run - {datetime.now(TEHRAN_TZ).strftime('%Y-%m-%d %H:%M:%S')}")

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("تلگرام تنظیم نشده!")
        return

    state = load_bot_state()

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
