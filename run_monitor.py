#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Runner برای GitHub Actions - اجرای یک‌باره با Proxy Pool
============================================================
این اسکریپت در GitHub Actions اجرا می‌شه و:
  1. توکن رو از env var (PORTAL_TOKEN) می‌خونه
  2. Proxy Pool رو راه‌اندازی می‌کنه
  3. درخواست به API می‌فرسته
  4. فیلتر می‌کنه
  5. نوتیف تلگرام می‌فرسته
  6. state.json رو آپدیت می‌کنه (workflow بعدی commit می‌کنه)

نحوه اجرای محلی برای تست:
  PORTAL_TOKEN=eyJ... TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python run_monitor.py
"""

import os
import sys
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta

# ============================================================
# تنظیمات لاگ
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# ============================================================
# اضافه کردن مسیر فعلی
# ============================================================
sys.path.insert(0, str(Path(__file__).resolve().parent))

# ============================================================
# ایمپورت‌های داخلی
# ============================================================
from proxy_pool import ProxyPool
from shift_monitor import (
    TokenManager, StateManager, JobFilter, Notifier, JobFetcher
)


# ============================================================
# خوندن تنظیمات از Environment Variables
# ============================================================
def get_config():
    # پارس کردن target_weekdays از env var
    # فرمت‌های قابل قبول:
    #   "monday,tuesday,friday"
    #   "دوشنبه,سه‌شنبه,جمعه"
    #   "0,1,4"
    #   "" (خالی = همه روزها)
    weekdays_str = os.getenv('FILTER_TARGET_WEEKDAYS', '')
    target_weekdays = [w.strip() for w in weekdays_str.split(',') if w.strip()] if weekdays_str else []

    return {
        'telegram_bot_token': os.getenv('TELEGRAM_BOT_TOKEN', ''),
        'telegram_chat_id': os.getenv('TELEGRAM_CHAT_ID', ''),
        'filters': {
            'job_titles': [
                t.strip() for t in os.getenv('FILTER_JOB_TITLES', 'Stow,Pick').split(',')
                if t.strip()
            ],
            'location': os.getenv('FILTER_LOCATION', 'دانش'),
            'start_hour': int(os.getenv('FILTER_START_HOUR', '7')),
            'start_minute': int(os.getenv('FILTER_START_MINUTE', '0')),
            'end_hour': int(os.getenv('FILTER_END_HOUR', '17')),
            'end_minute': int(os.getenv('FILTER_END_MINUTE', '0')),
            'exclude_full_capacity': os.getenv('EXCLUDE_FULL_CAPACITY', 'true').lower() == 'true',
            'target_weekdays': target_weekdays,
            'date_filter_mode': os.getenv('FILTER_DATE_MODE', 'shift_date'),
        },
        'api_url': os.getenv('API_URL', 'https://staffing-api.example.com/api/seeker/v1/jobs?page=1'),
        'request_timeout_seconds': 15,
        'max_retries': 2,
    }


# ============================================================
# تابع اصلی
# ============================================================
async def main():
    logger.info("=" * 60)
    logger.info(f"🚀 GitHub Actions: Shift Monitor - {datetime.now(TEHRAN_TZ).strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    config = get_config()
    notifier = Notifier(config)

    # بررسی متغیرهای ضروری
    if not config['telegram_bot_token'] or not config['telegram_chat_id']:
        logger.error("❌ TELEGRAM_BOT_TOKEN یا TELEGRAM_CHAT_ID تنظیم نشده!")
        logger.error("در GitHub repo → Settings → Secrets and variables → Actions اضافه کن")
        return False

    # خوندن توکن (از env var یا فایل)
    token = os.getenv('PORTAL_TOKEN')
    if not token:
        # برای تست محلی، از فایل بخون
        token = TokenManager.load()

    if not token:
        logger.error("❌ توکن یافت نشد! PORTAL_TOKEN secret رو تنظیم کن.")
        notifier.notify_error('TOKEN_EXPIRED', 'PORTAL_TOKEN تنظیم نشده.')
        return False

    if TokenManager.is_expired(token):
        logger.error("❌ توکن منقضی شده!")
        notifier.notify_error('TOKEN_EXPIRED')
        return False

    info = TokenManager.get_info(token)
    if info:
        logger.info(f"✓ توکن معتبر. User ID: {info.get('user_id')}")

    # راه‌اندازی Proxy Pool - حالت lazy (بدون health check کامل)
    logger.info("🌐 در حال راه‌اندازی Proxy Pool (lazy mode)...")
    pool = ProxyPool(refresh_interval_minutes=60)
    try:
        await pool.initialize(lazy=True)
    except Exception as e:
        logger.error(f"خطا در proxy pool: {e}")

    stats = pool.get_stats()
    logger.info(f"✓ Proxy Pool: {stats['total']} پروکسی fetch شد (بدون تست)")

    if stats['total'] == 0:
        logger.error("❌ هیچ پروکسی‌ای fetch نشد!")
        notifier.notify_error('PROXY_ERROR', 'هیچ پروکسی‌ای از منابع fetch نشد.')
        return False

    # تابع تست پروکسی - درخواست واقعی به API
    # ★ fetcher سریع برای تست: timeout کوتاه (8s) و بدون retry
    # تا بتونیم ۴۰ پروکسی رو تو زمان محدود GitHub Actions تست کنیم
    fast_config = dict(config)
    fast_config['request_timeout_seconds'] = 8
    fast_config['max_retries'] = 0
    fast_fetcher = JobFetcher(fast_config)
    final_data = [None]  # برای ذخیره data موفق

    def test_proxy(proxy):
        """تست پروکسی با درخواست واقعی به API.

        این تابع همزمان هم پروکسی رو تست می‌کنه هم درخواست اصلی رو انجام می‌ده.
        اگه موفق بشه، data رو در final_data ذخیره می‌کنه.

        Returns:
            - True اگه پروکسی کار کرد و data دریافت شد
            - False در غیر این صورت
        """
        try:
            data, error = fast_fetcher.fetch(token, proxy_url=proxy.url)
            # 200 = موفق کامل
            if data:
                final_data[0] = data
                return True
            # 401 = توکن منقضی شده (پروکسی کار می‌کنه ولی توکن مشکل داره)
            if error == 'TOKEN_EXPIRED':
                return True  # پروکسی سالمه، توکن مشکل داره
            return False
        except Exception:
            return False

    # پیدا کردن اولین پروکسی کارکردی
    logger.info("🔍 تست پروکسی‌ها یکی یکی تا پیدا کردن اولین کارکردی...")
    # ★ همه pool (24 تا) تست می‌شن، نه فقط 15 تا
    proxy = await pool.find_working_proxy(test_proxy, max_attempts=len(pool.proxies))

    if not proxy:
        logger.error("❌ هیچ پروکسی کارکردی پیدا نشد!")
        notifier.notify_error('PROXY_ERROR', 'هیچ پروکسی کارکردی پیدا نشد.')
        return False

    logger.info(f"✓ استفاده از پروکسی: {proxy.url}")

    # اگه data رو از تابع تست گرفتیم، استفاده کنیم
    data = final_data[0]

    if not data:
        # یعنی پروکسی کار کرد ولی توکن منقضی شده (error = TOKEN_EXPIRED)
        notifier.notify_error('TOKEN_EXPIRED')
        return False

    logger.info(f"✓ موفق! {len(data.get('data', []))} شیفت دریافت شد.")


    # فیلتر شیفت‌ها
    job_filter = JobFilter(config['filters'])
    state = StateManager.load()

    # آیا auto-apply فعال هست؟
    auto_apply = os.getenv('AUTO_APPLY', 'false').lower() == 'true'
    if auto_apply:
        logger.info("🤖 Auto-apply فعال هست. شیفت‌های match شده خودکار رزرو می‌شن.")
    else:
        logger.info("📢 Auto-Apply غیرفعال. فقط نوتیف تلگرام ارسال می‌شه.")

    matched_shifts = []
    new_shifts = []

    for job in data.get('data', []):
        if job_filter.matches(job):
            matched_shifts.append(job)
            # فقط شیفت‌هایی که قبلاً نوتیف ندادیم
            if not StateManager.is_notified(state, job.get('id')):
                new_shifts.append(job)

    logger.info(f"📊 کل: {len(data.get('data', []))} | Match: {len(matched_shifts)} | جدید: {len(new_shifts)}")

    # پردازش شیفت‌های جدید
    applicator = None
    if auto_apply:
        from shift_monitor import JobApplicator
        applicator = JobApplicator(config)

        # پاک کردن تاریخ‌های گذشته (تمیزکاری)
        StateManager.cleanup_old_dates(state)

        # ★ فیلتر اولیه: قبل از هر تلاشی، شیفت‌هایی که تاریخشون applied هست رو حذف کن
        # اینطوری هیچ ریکوئستی به سرور برای اون روز نمی‌ره
        original_count = len(new_shifts)
        filtered_shifts = []
        skipped_dates = set()

        for job in new_shifts:
            shift_date_str = (job.get('date', {}) or {}).get('date', '')[:10]
            hash_id = job.get('hash_id', '')

            # اگه شیفت قبلاً applied شده، skip
            if hash_id and StateManager.is_applied(state, hash_id):
                logger.info(f"⏭️ شیفت {hash_id} قبلاً رزرو شده، skip.")
                skipped_dates.add(shift_date_str)
                continue

            # اگه تاریخ شیفت قبلاً applied شده، skip
            if shift_date_str and StateManager.is_date_applied(state, shift_date_str):
                skipped_dates.add(shift_date_str)
                continue

            filtered_shifts.append(job)

        # نشون بده چند شیفت skip شدن
        skipped_count = original_count - len(filtered_shifts)
        if skipped_count > 0:
            logger.info(f"🔒 {skipped_count} شیفت skip شد (تاریخ‌های applied: {', '.join(sorted(skipped_dates))})")

        new_shifts = filtered_shifts

    # اگه بعد از فیلتر هیچ شیفت جدیدی نموند، تموم کن
    if not new_shifts:
        logger.info("✓ هیچ شیفت جدیدی برای پردازش نیست.")
        state['last_check'] = datetime.now(TEHRAN_TZ).isoformat()
        StateManager.save(state)
        logger.info("✓ بررسی کامل شد.")
        return True

    for job in new_shifts:
        hash_id = job.get('hash_id', '')
        # استخراج تاریخ شیفت (به فرمت YYYY-MM-DD)
        shift_date_str = (job.get('date', {}) or {}).get('date', '')[:10]

        if auto_apply and hash_id:
            # (چک‌های is_applied و is_date_applied قبلاً تو فیلتر اولیه انجام شدن)
            # ولی برای اطمینان دوباره چک می‌کنیم
            if StateManager.is_applied(state, hash_id):
                StateManager.mark_notified(state, job.get('id'))
                continue

            if shift_date_str and StateManager.is_date_applied(state, shift_date_str):
                StateManager.mark_notified(state, job.get('id'))
                continue

            # تلاش برای ثبت درخواست با چند پروکسی مختلف
            success = False
            msg = ''
            max_apply_attempts = 5

            apply_proxies = [proxy]
            for p in pool.proxies[:max_apply_attempts]:
                if p.url != proxy.url:
                    apply_proxies.append(p)
                    if len(apply_proxies) >= max_apply_attempts:
                        break

            for i, try_proxy in enumerate(apply_proxies):
                logger.info(f"📝 تلاش {i+1}/{len(apply_proxies)} برای رزرو شیفت {hash_id} (تاریخ {shift_date_str}) با پروکسی {try_proxy.url}")
                success, msg = applicator.apply(token, hash_id, proxy_url=try_proxy.url)

                if success:
                    break

                if 'TOKEN_EXPIRED' in msg:
                    break

                # اگه خطای validation بود (duplicate یا تداخل زمانی)،
                # یعنی برای این روز قبلاً شیفت رزرو شده. retry نکن.
                if 'VALIDATION_ERROR' in msg or 'CONFLICT' in msg or 'duplicate' in msg.lower():
                    # ★ ثبت به‌عنوان applied (تا دوباره تلاش نکنه)
                    StateManager.mark_applied(state, hash_id)
                    if shift_date_str:
                        StateManager.mark_date_applied(state, shift_date_str)
                        logger.info(f"🔒 تاریخ {shift_date_str} به‌عنوان applied ثبت شد (validation/conflict)")
                    break

                logger.warning(f"✗ تلاش {i+1} ناموفف: {msg}")
                await asyncio.sleep(1)

            if success:
                # ثبت موفق
                StateManager.mark_applied(state, hash_id)
                # ★ ثبت تاریخ به‌عنوان applied (تا برای این روز دیگه رزرو نکنیم)
                if shift_date_str:
                    StateManager.mark_date_applied(state, shift_date_str)
                StateManager.mark_notified(state, job.get('id'))
                notifier.notify_shift_applied(job, msg)
                logger.info(f"✓ رزرو شد: {hash_id} (تاریخ {shift_date_str})")
                logger.info(f"🔒 برای تاریخ {shift_date_str} دیگر شیفت دیگه‌ای رزرو نخواهد شد")
            else:
                # ثبت ناموفق
                StateManager.mark_notified(state, job.get('id'))
                # ★ اگه خطای validation بود، پیام تلگرام رو امن کن (escape HTML)
                safe_msg = msg.replace('<', '&lt;').replace('>', '&gt;')
                notifier.notify_apply_failed(job, safe_msg)
                logger.warning(f"✗ رزرو ناموفق بعد از {len(apply_proxies)} تلاش: {hash_id} - {msg}")

                if 'TOKEN_EXPIRED' in msg:
                    notifier.notify_error('TOKEN_EXPIRED')
                    break

            await asyncio.sleep(2)
        else:
            # فقط نوتیف بده (بدون رزرو)
            notifier.notify_shift_found(job)
            StateManager.mark_notified(state, job.get('id'))
            await asyncio.sleep(1)

    # آپدیت state
    state['last_check'] = datetime.now(TEHRAN_TZ).isoformat()
    StateManager.save(state)

    logger.info("✓ بررسی کامل شد.")
    return True


if __name__ == '__main__':
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
