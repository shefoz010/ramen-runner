import asyncio
import base64
import json
import os
import re
import signal
import sys
import time
from urllib.parse import parse_qs, urlparse

import requests
from telethon import TelegramClient
from telethon.errors import AuthKeyDuplicatedError, FloodWaitError
from telethon.sessions import StringSession

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

START_TIME = time.time()
# 5 ساعات لكل دورة (أقل بمسافة آمنة من حد الـ 6 ساعات في GitHub Actions)
MAX_RUNTIME = int(os.environ.get('MAX_RUNTIME_SECONDS', str(5 * 3600)))

WAIT_SECONDS = int(os.environ.get('WAIT_SECONDS', '125'))
BOT_REPLY_TIMEOUT = int(os.environ.get('BOT_REPLY_TIMEOUT', '90'))
MAX_SEND_RETRIES = 2

BOT_USERNAME = os.environ.get('BOT_USERNAME', 'ramenss_bot')
CHANNEL_NAME = os.environ.get('CHANNEL_NAME', 'Daily School Assignment')
PROGRESS_FILE = os.environ.get('PROGRESS_FILE', 'progress_fresh.json')
PARTNER_PROGRESS_FILE = os.environ.get('PARTNER_PROGRESS_FILE', '').strip()
DIRECTION = os.environ.get('DIRECTION', 'forward').strip().lower()
SESSION_NAME = os.environ.get('TELEGRAM_SESSION', 'fresh_account')
CONFIG_FILE = 'telegram_api_config.json'

stop_requested = False


def _handle_stop_signal(signum, _frame):
    global stop_requested
    print(f'\n⚠️ استلام إشارة إيقاف ({signum}) — جاري حفظ التقدم والإغلاق بأمان...', flush=True)
    stop_requested = True


signal.signal(signal.SIGINT, _handle_stop_signal)
if hasattr(signal, 'SIGTERM'):
    signal.signal(signal.SIGTERM, _handle_stop_signal)


def time_left() -> float:
    return MAX_RUNTIME - (time.time() - START_TIME)


async def interruptible_sleep(seconds: float) -> bool:
    """ينتظر المدة المحددة بدقة مع الاستجابة الفورية لإشارات الإيقاف."""
    end_time = time.time() + max(0.0, seconds)
    while not stop_requested:
        remaining = end_time - time.time()
        if remaining <= 0:
            return True
        await asyncio.sleep(min(1.0, remaining))
    return False


def atomic_save_state(state: dict, path: str) -> None:
    tmp_path = f'{path}.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp_path, path)


def load_api_credentials() -> tuple[int, str]:
    env_id = os.environ.get('TELEGRAM_API_ID', '').strip()
    env_hash = os.environ.get('TELEGRAM_API_HASH', '').strip()
    if env_id.isdigit() and env_hash:
        return int(env_id), env_hash

    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            if cfg.get('api_id') and cfg.get('api_hash'):
                return int(cfg['api_id']), str(cfg['api_hash'])
        except Exception:
            pass

    print(
        '❌ لم يتم العثور على TELEGRAM_API_ID و TELEGRAM_API_HASH! أضفهم في GitHub Secrets.',
        flush=True,
    )
    sys.exit(1)


def build_session():
    string_session = os.environ.get('TELEGRAM_STRING_SESSION', '').strip()
    if string_session:
        print('🔐 استخدام StringSession آمنة في الذاكرة (بدون قفل ملفات).', flush=True)
        return StringSession(string_session)

    session_b64 = os.environ.get('SESSION_BASE64', '').strip()
    session_file = f'{SESSION_NAME}.session'
    if session_b64 and not os.path.exists(session_file):
        with open(session_file, 'wb') as f:
            f.write(base64.b64decode(session_b64))
        print(f'🔐 تم فك تشفير {session_file} من Secret.', flush=True)

    if os.path.exists(session_file):
        return SESSION_NAME

    print(
        '❌ لم يتم العثور على جلسة تيليجرام! أضف TELEGRAM_STRING_SESSION في GitHub Secrets.',
        flush=True,
    )
    sys.exit(1)


def bypass_tinyurl(tiny_url: str) -> tuple[str | None, str | None]:
    last_error = None
    for attempt in range(1, 4):
        s = requests.Session()
        s.headers.update(
            {
                'User-Agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
                )
            }
        )
        direct_url = tiny_url.replace('/preview/deprecated/', '/').replace('/preview/', '/')
        try:
            r = s.get(direct_url, allow_redirects=False, timeout=15)
            location = r.headers.get('Location')
            if not location:
                return None, f'No redirect location (HTTP {r.status_code})'
            parsed = urlparse(location)
            code = parse_qs(parsed.query).get('code', [None])[0]
            if not code:
                return None, 'No code in redirect URL'
            host = f'https://{parsed.hostname}'
            s.post(f'{host}/api/progress.php', json={'code': code, 'step': 1}, timeout=15)
            s.post(f'{host}/api/progress.php', json={'code': code, 'step': 2}, timeout=15)
            gate_res = s.post(f'{host}/api/adgate.php', json={'code': code}, timeout=15).json()
            if gate_res.get('pixel_url'):
                s.get(f"{host}{gate_res['pixel_url']}&cb={int(time.time() * 1000)}", timeout=15)
            payload = {
                'code': code,
                'secret': 'RAMEN_TOWN_2026',
                'gate_token': gate_res.get('gate_token'),
            }
            final_res = s.post(f'{host}/api/resolvelink.php', json=payload, timeout=15).json()
            link = final_res.get('link')
            if link:
                return link, None
            last_error = f'Empty link in response: {final_res}'
        except Exception as e:
            last_error = str(e)

        if attempt < 3:
            time.sleep(4)

    return None, last_error


async def load_or_scrape_links(client: TelegramClient) -> dict:
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
            state = json.load(f)
        if state.get('links'):
            state.setdefault('processed_count', 0)
            state.setdefault('next_allowed_at', 0.0)
            state.setdefault('failed_links', [])
            print(
                f'📂 تم تحميل {len(state["links"])} رابط | المنجز: {state["processed_count"]}',
                flush=True,
            )
            return state

    print('🔍 ملف الروابط فارغ — جاري السحب من القناة...', flush=True)
    channel_entity = None
    async for dialog in client.iter_dialogs():
        if CHANNEL_NAME.lower() in (dialog.title or '').lower():
            channel_entity = dialog.entity
            break

    if not channel_entity:
        print('❌ لم يتم العثور على القناة في هذا الحساب وملف التقدم غير موجود!', flush=True)
        sys.exit(1)

    links_list = []
    async for message in client.iter_messages(channel_entity, reverse=True):
        if message.text:
            for m in re.findall(r'https://tinyurl\.com/[a-zA-Z0-9]+', message.text):
                if m not in links_list:
                    links_list.append(m)

    state = {
        'links': links_list,
        'processed_count': 0,
        'next_allowed_at': 0.0,
        'failed_links': [],
    }
    atomic_save_state(state, PROGRESS_FILE)
    print(f'✅ تم سحب وحفظ {len(links_list)} رابط!', flush=True)
    return state


async def send_and_wait_reply(
    client: TelegramClient, me_id: int, final_link: str
) -> tuple[bool, int]:
    """يرسل الأمر للبوت وينتظر الرد فعلياً مع معالجة FloodWait وأي تأخير."""
    last_msgs = await client.get_messages(BOT_USERNAME, limit=1)
    last_id = last_msgs[0].id if last_msgs else 0

    start_payload = final_link.split('start=')[-1].strip() if 'start=' in final_link else ''

    try:
        if start_payload:
            await client.send_message(BOT_USERNAME, f'/start {start_payload}')
        else:
            await client.send_message(BOT_USERNAME, final_link)
            await asyncio.sleep(2)
            await client.send_message(BOT_USERNAME, '/start')
    except FloodWaitError as e:
        extra_wait = int(e.seconds) + 10
        print(f'    🛑 تيليجرام طلب انتظار FloodWait لمدة {e.seconds}s — تسجيل مهلة {extra_wait}s بأمان...', flush=True)
        return False, extra_wait

    print(f'    [⏳] ننتظر رد @{BOT_USERNAME} (حد أقصى {BOT_REPLY_TIMEOUT}s)...', flush=True)
    wait_start = time.time()
    while not stop_requested and (time.time() - wait_start) < BOT_REPLY_TIMEOUT:
        await asyncio.sleep(3)
        msgs = await client.get_messages(BOT_USERNAME, limit=3)
        bot_msgs = [m for m in msgs if m.id > last_id and m.sender_id != me_id]
        if bot_msgs:
            newest = bot_msgs[0]
            text_lower = (newest.raw_text or '').lower()
            # فحص فقط لو البوت أرسل رسالة تقييد سرعة صريحة (وليس رسالة حذف تلقائي للملف)
            wait_match = re.search(
                r'(?:try again in|slow down|rate[\s_-]*limit|too many|انتظر\s+)[^\d]{0,15}(\d{1,4})',
                text_lower,
            )
            if wait_match and not newest.media:
                bot_cooldown = max(WAIT_SECONDS, int(wait_match.group(1)) + 10)
                print(
                    f'    ⚠️ البوت طلب تهدئة صريحة في رسالته — سننتظر {bot_cooldown}s ونعيد نفس الرابط.',
                    flush=True,
                )
                return False, bot_cooldown

            # ننتظر ثانيتين إضافيتين لضمان اكتمال وصول الملف لو البوت يرسل أكثر من رسالة
            await asyncio.sleep(2)
            print('    [✔] وصل رد البوت بالملف بنجاح!', flush=True)
            return True, WAIT_SECONDS

    print(f'    ⚠️ لم يرد البوت خلال {BOT_REPLY_TIMEOUT} ثانية.', flush=True)
    return False, WAIT_SECONDS


def get_partner_done() -> int:
    if not PARTNER_PROGRESS_FILE or not os.path.exists(PARTNER_PROGRESS_FILE):
        return 0
    try:
        with open(PARTNER_PROGRESS_FILE, 'r', encoding='utf-8') as f:
            return int(json.load(f).get('processed_count', 0))
    except Exception:
        return 0


def resolve_target_index(done_count: int, total: int) -> int:
    return (total - 1 - done_count) if DIRECTION == 'reverse' else done_count


def met_in_middle(target_idx: int, total: int) -> tuple[bool, int]:
    partner_done = get_partner_done()
    if partner_done <= 0:
        return False, 0
    if DIRECTION == 'reverse':
        return target_idx < partner_done, partner_done
    return target_idx >= (total - partner_done), partner_done


async def main():
    api_id, api_hash = load_api_credentials()
    session = build_session()

    client = TelegramClient(session, api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            print('❌ الجلسة غير مسجلة الدخول أو تم إلغاؤها من تيليجرام!', flush=True)
            sys.exit(1)

        me = await client.get_me()
        dir_label = 'عكسي (من الأخير للأول ⬅️)' if DIRECTION == 'reverse' else 'تصاعدي (من الأول للأخير ➡️)'
        print('=' * 65, flush=True)
        print(f'✅ متصل بحساب: {me.first_name} (@{me.username or "no_username"}) | ID: {me.id}', flush=True)
        print(f'🧭 الاتجاه: {dir_label} | الانتظار الصارم: {WAIT_SECONDS} ثانية', flush=True)
        print('=' * 65, flush=True)

        state = await load_or_scrape_links(client)
        all_links = state['links']
        done_count = int(state.get('processed_count', 0))
        total = len(all_links)

        target_idx = resolve_target_index(done_count, total)
        met, partner_done = met_in_middle(target_idx, total)
        if done_count >= total or target_idx < 0 or met:
            print(
                f'🎉 جميع الروابط مكتملة بالفعل! (تقدمنا: {done_count} | تقدم الحساب الآخر: {partner_done} | الإجمالي: {total})',
                flush=True,
            )
            return

        print(f'🚀 استئناف العمل من الرابط [{target_idx + 1}/{total}] (المنجز بهذا الحساب: {done_count})', flush=True)

        while done_count < total and not stop_requested:
            target_idx = resolve_target_index(done_count, total)
            if target_idx < 0 or target_idx >= total:
                break
            met, partner_done = met_in_middle(target_idx, total)
            if met:
                print(
                    f'\n🤝 التقى الحسابان في المنتصف! (هذا الحساب: {done_count} | الحساب الآخر: {partner_done} | الإجمالي: {total}) — إيقاف آمن.',
                    flush=True,
                )
                break

            # 1) ضمان وجود وقت كافٍ في الدورة الحالية قبل البدء برابط جديد
            if time_left() < (WAIT_SECONDS + BOT_REPLY_TIMEOUT + 45):
                print(
                    f'\n⏰ اقتربت نهاية دورة الـ 5 ساعات (متبقي {int(time_left())}s) — '
                    f'حفظ التقدم عند {done_count} رابط لتكمل الدورة التالية بسلاسة.',
                    flush=True,
                )
                break

            # 2) احترام وقت التهدئة الصارم (حتى لو كانت بداية دورة جديدة بعد دورة سابقة!)
            now = time.time()
            next_allowed_at = float(state.get('next_allowed_at', 0.0))
            if next_allowed_at > now:
                gap = next_allowed_at - now
                budget = max(0.0, time_left() - 180)
                if gap > budget:
                    print(
                        f'🛡️ التهدئة المتبقية ({gap:.0f}s) تتجاوز وقت الدورة — '
                        f'انتظار {budget:.0f}s ثم تسليم الراية للدورة التالية بأمان.',
                        flush=True,
                    )
                    await interruptible_sleep(budget)
                    break
                print(f'🛡️ انتظار {gap:.1f}s لإتمام الـ {WAIT_SECONDS} ثانية كاملة قبل الإرسال...', flush=True)
                if not await interruptible_sleep(gap):
                    break

            if stop_requested:
                break

            tiny_url = all_links[target_idx]
            print(f'\n[{target_idx + 1}/{total}] (تقدم الحساب: {done_count + 1}) 🔗 جاري تخطي: {tiny_url}', flush=True)
            final_link, error = bypass_tinyurl(tiny_url)

            if not final_link:
                print(f'    ❌ تعذر تخطي الرابط بعد 3 محاولات ({error}) — تسجيله وتخطيه بأمان.', flush=True)
                failed = state.setdefault('failed_links', [])
                failed.append({'index': target_idx + 1, 'url': tiny_url, 'reason': f'bypass_failed: {error}'})
                done_count += 1
                state['processed_count'] = done_count
                atomic_save_state(state, PROGRESS_FILE)
                continue

            print(f'    ✅ تم التخطي: {final_link}', flush=True)

            delivered = False
            deferred_for_next_run = False
            for send_attempt in range(1, MAX_SEND_RETRIES + 1):
                if stop_requested:
                    break
                ok, cooldown_seconds = await send_and_wait_reply(client, me.id, final_link)
                # نسجل وقت السماح القادم فوراً بعد كل تفاعل مع البوت لمنع أي حظر!
                state['last_sent_at'] = time.time()
                state['next_allowed_at'] = time.time() + cooldown_seconds
                atomic_save_state(state, PROGRESS_FILE)

                if ok:
                    delivered = True
                    break

                if send_attempt < MAX_SEND_RETRIES and not stop_requested:
                    if cooldown_seconds > max(0.0, time_left() - 60):
                        print(
                            f'    ⏰ مهلة الانتظار ({cooldown_seconds}s) أطول من المتبقي في الدورة — '
                            f'حفظ التوقيت وتسليم الراية للدورة التالية لإعادة الرابط [{target_idx + 1}].',
                            flush=True,
                        )
                        deferred_for_next_run = True
                        break
                    print(
                        f'    🔄 انتظار {cooldown_seconds}s ثم إعادة المحاولة ({send_attempt + 1}/{MAX_SEND_RETRIES})...',
                        flush=True,
                    )
                    if not await interruptible_sleep(cooldown_seconds):
                        break

            if deferred_for_next_run or (stop_requested and not delivered):
                break

            if not delivered:
                print(
                    f'    ⚠️ لم يستجب البوت للرابط [{target_idx + 1}] بعد {MAX_SEND_RETRIES} محاولات — تسجيله للمراجعة والمتابعة.',
                    flush=True,
                )
                failed = state.setdefault('failed_links', [])
                failed.append({'index': target_idx + 1, 'url': tiny_url, 'final_link': final_link, 'reason': 'bot_no_reply'})

            done_count += 1
            state['processed_count'] = done_count
            atomic_save_state(state, PROGRESS_FILE)

            # الانتظار الكامل داخل نفس الدورة لو لسه فيه وقت وروابط متبقية
            if done_count < total and not stop_requested and time_left() >= (WAIT_SECONDS + 30):
                remaining_wait = max(0.0, float(state['next_allowed_at']) - time.time())
                print(f'    ⏱️ تهدئة أمان {int(round(remaining_wait))} ثانية قبل الرابط التالي...', flush=True)
                if not await interruptible_sleep(remaining_wait):
                    break

        print(f'\n💾 تم حفظ التقدم بأمان (منجز بهذا الحساب: {state["processed_count"]} رابط).', flush=True)

    except AuthKeyDuplicatedError:
        print(
            '\n❌ خطأ AuthKeyDuplicatedError: الجلسة مفتوحة من جهازين/مكانين في نفس اللحظة! '
            'تأكد من إغلاق السكريبت على جهازك أثناء عمل GitHub Actions.',
            flush=True,
        )
        sys.exit(1)
    finally:
        await client.disconnect()


if __name__ == '__main__':
    asyncio.run(main())
