import asyncio
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import requests
from flask import Flask, jsonify
from telethon import TelegramClient
from telethon.errors import AuthKeyDuplicatedError, FloodWaitError
from telethon.sessions import StringSession

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

# تقليل إزعاج سجلات Flask في الـ Console
logging.getLogger('werkzeug').setLevel(logging.ERROR)

PORT = int(os.environ.get('PORT', '10000'))
WAIT_SECONDS = int(os.environ.get('WAIT_SECONDS', '125'))
BOT_REPLY_TIMEOUT = int(os.environ.get('BOT_REPLY_TIMEOUT', '90'))
STARTUP_GRACE_SECONDS = int(os.environ.get('STARTUP_GRACE_SECONDS', '20'))
MAX_SEND_RETRIES = 2

BOT_USERNAME = os.environ.get('BOT_USERNAME', 'ramenss_bot')
PROGRESS_FILE = os.environ.get('PROGRESS_FILE', 'progress_fresh.json')
STATE_TAG = 'RAMEN_PROGRESS_V1:'

stop_requested = False
START_TS = time.time()

live_status = {
    'phase': 'starting',
    'account': None,
    'processed': 0,
    'total': 0,
    'current_link': None,
    'next_allowed_at': 0.0,
    'last_update': time.time(),
}

app = Flask(__name__)


@app.route('/')
def index():
    now = time.time()
    wait_rem = max(0, int(round(live_status['next_allowed_at'] - now)))
    uptime_min = int((now - START_TS) // 60)
    proc = live_status['processed']
    tot = live_status['total']
    return (
        f"<html><head><meta charset='utf-8'><title>Ramen Bot 24/7</title></head>"
        f"<body style='font-family:sans-serif;direction:rtl;padding:24px;background:#111;color:#eee;'>"
        f"<h2>🤖 حالة البوت المباشرة (24/7)</h2>"
        f"<p><b>الحالة:</b> {live_status['phase']}</p>"
        f"<p><b>الحساب:</b> {live_status['account'] or 'جاري الاتصال...'}</p>"
        f"<p><b>التقدم المحفوظ:</b> {proc} / {tot}</p>"
        f"<p><b>الرابط الحالي:</b> {live_status['current_link'] or '-'}</p>"
        f"<p><b>الانتظار المتبقي قبل الإرسال القادم:</b> {wait_rem} ثانية (الحد الصارم: {WAIT_SECONDS}s)</p>"
        f"<p><b>مدة التشغيل الحالية:</b> {uptime_min} دقيقة</p>"
        f"</body></html>",
        200,
    )


@app.route('/health')
def health():
    return jsonify({'ok': True, **live_status})


def start_web_server():
    def _run():
        app.run(host='0.0.0.0', port=PORT, threaded=True, use_reloader=False)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    print(f'🌐 Web health server listening on port {PORT}', flush=True)


def _handle_stop_signal(signum, _frame):
    global stop_requested
    print(f'\n⚠️ استلام إشارة إيقاف ({signum}) — جاري فصل الجلسة بأمان فوري...', flush=True)
    stop_requested = True


signal.signal(signal.SIGINT, _handle_stop_signal)
if hasattr(signal, 'SIGTERM'):
    signal.signal(signal.SIGTERM, _handle_stop_signal)


async def interruptible_sleep(seconds: float) -> bool:
    end_time = time.time() + max(0.0, seconds)
    while not stop_requested:
        rem = end_time - time.time()
        if rem <= 0:
            return True
        await asyncio.sleep(min(1.0, rem))
    return False


def atomic_save_local(state: dict) -> None:
    tmp = f'{PROGRESS_FILE}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, PROGRESS_FILE)


def format_cloud_message(state: dict) -> str:
    payload = {
        'processed_count': int(state.get('processed_count', 0)),
        'next_allowed_at': round(float(state.get('next_allowed_at', 0.0)), 2),
        'failed_links': state.get('failed_links', [])[-25:],
    }
    total = len(state.get('links', []))
    return (
        f'🤖 تقدم بوت الملفات التلقائي: {payload["processed_count"]} / {total}\n'
        f'⏱️ التهدئة الصارمة: {WAIT_SECONDS} ثانية\n'
        f'{STATE_TAG}{json.dumps(payload, ensure_ascii=False)}'
    )


async def load_cloud_state(client: TelegramClient, state: dict) -> int | None:
    """يقرأ آخر تقدم محفوظ من الرسائل المحفوظة (Saved Messages) لضمان عدم ضياع التقدم عند أي إعادة تشغيل."""
    try:
        msgs = await client.get_messages('me', limit=15)
        for m in msgs:
            txt = m.raw_text or ''
            if STATE_TAG in txt:
                raw_json = txt.split(STATE_TAG, 1)[1].strip()
                cloud = json.loads(raw_json)
                cloud_proc = int(cloud.get('processed_count', 0))
                local_proc = int(state.get('processed_count', 0))
                if cloud_proc >= local_proc:
                    state['processed_count'] = cloud_proc
                    state['next_allowed_at'] = max(
                        float(state.get('next_allowed_at', 0.0)),
                        float(cloud.get('next_allowed_at', 0.0)),
                    )
                    if cloud.get('failed_links'):
                        state['failed_links'] = cloud['failed_links']
                    print(
                        f'☁️ تم استرجاع التقدم السحابي من الرسائل المحفوظة: {cloud_proc}/{len(state["links"])}',
                        flush=True,
                    )
                return m.id
    except Exception as e:
        print(f'⚠️ تعذر قراءة الحالة السحابية المبدئية (سيستخدم الملف المحلي): {e}', flush=True)
    return None


async def save_cloud_state(client: TelegramClient, state: dict, msg_id: int | None) -> int | None:
    text = format_cloud_message(state)
    try:
        if msg_id:
            await client.edit_message('me', msg_id, text)
            return msg_id
        sent = await client.send_message('me', text)
        return sent.id
    except Exception:
        try:
            sent = await client.send_message('me', text)
            return sent.id
        except Exception as e:
            print(f'⚠️ تعذر تحديث الرسائل المحفوظة مؤقتاً: {e}', flush=True)
            return msg_id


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
            last_error = f'Empty link: {final_res}'
        except Exception as e:
            last_error = str(e)
        if attempt < 3:
            time.sleep(4)
    return None, last_error


async def send_and_wait_reply(
    client: TelegramClient, me_id: int, final_link: str
) -> tuple[bool, int]:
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
        extra = int(e.seconds) + 10
        print(f'    🛑 FloodWait {e.seconds}s — الانتظار {extra}s...', flush=True)
        await interruptible_sleep(extra)
        return False, extra

    print(f'    [⏳] ننتظر رد @{BOT_USERNAME} (حد أقصى {BOT_REPLY_TIMEOUT}s)...', flush=True)
    wait_start = time.time()
    while not stop_requested and (time.time() - wait_start) < BOT_REPLY_TIMEOUT:
        await asyncio.sleep(3)
        msgs = await client.get_messages(BOT_USERNAME, limit=3)
        bot_msgs = [m for m in msgs if m.id > last_id and m.sender_id != me_id]
        if bot_msgs:
            newest = bot_msgs[0]
            text_lower = (newest.raw_text or '').lower()
            wait_match = re.search(
                r'(?:try again in|slow down|rate[\s_-]*limit|too many|انتظر\s+)[^\d]{0,15}(\d{1,4})',
                text_lower,
            )
            if wait_match and not newest.media:
                bot_cooldown = max(WAIT_SECONDS, int(wait_match.group(1)) + 10)
                print(f'    ⚠️ البوت طلب تهدئة {bot_cooldown}s — سننتظر ونعيد الرابط.', flush=True)
                return False, bot_cooldown

            await asyncio.sleep(2)
            print('    [✔] وصل رد البوت بالملف بنجاح!', flush=True)
            return True, WAIT_SECONDS

    print(f'    ⚠️ لم يرد البوت خلال {BOT_REPLY_TIMEOUT} ثانية.', flush=True)
    return False, WAIT_SECONDS


async def main():
    # 1) تشغيل سيرفر الويب فوراً حتى ينجح فحص Render ويغلق أي حاوية قديمة فوراً
    start_web_server()

    api_id_str = os.environ.get('TELEGRAM_API_ID', '').strip()
    api_hash = os.environ.get('TELEGRAM_API_HASH', '').strip()
    string_session = os.environ.get('TELEGRAM_STRING_SESSION', '').strip()

    if not api_id_str.isdigit() or not api_hash or not string_session:
        live_status['phase'] = 'error: missing environment variables'
        print(
            '❌ متغيرات البيئة ناقصة! تأكد من إضافة TELEGRAM_API_ID و TELEGRAM_API_HASH و TELEGRAM_STRING_SESSION.',
            flush=True,
        )
        while not stop_requested:
            await asyncio.sleep(10)
        return

    # 2) مهلة أمان 20 ثانية لضمان إغلاق أي حاوية سابقة تماماً قبل فتح جلسة تيليجرام
    live_status['phase'] = f'grace_wait ({STARTUP_GRACE_SECONDS}s)'
    print(
        f'⏳ انتظار أمان {STARTUP_GRACE_SECONDS} ثانية لضمان عدم تداخل جلستين أثناء إعادة التشغيل...',
        flush=True,
    )
    if not await interruptible_sleep(STARTUP_GRACE_SECONDS):
        return

    with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
        state = json.load(f)
    state.setdefault('processed_count', 0)
    state.setdefault('next_allowed_at', 0.0)
    state.setdefault('failed_links', [])

    client = TelegramClient(StringSession(string_session), int(api_id_str), api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            live_status['phase'] = 'error: unauthorized session'
            print('❌ الجلسة غير مصرح بها في تيليجرام!', flush=True)
            return

        me = await client.get_me()
        live_status['account'] = f'{me.first_name} (ID: {me.id})'
        print(f'✅ متصل بحساب: {me.first_name} | ID: {me.id}', flush=True)

        cloud_msg_id = await load_cloud_state(client, state)
        cloud_msg_id = await save_cloud_state(client, state, cloud_msg_id)
        atomic_save_local(state)

        all_links = state['links']
        total = len(all_links)
        i = int(state['processed_count'])
        live_status['total'] = total
        live_status['processed'] = i

        if i >= total:
            live_status['phase'] = 'completed_all_links'
            print(f'🎉 اكتملت جميع الروابط ({i}/{total})!', flush=True)
            while not stop_requested:
                await asyncio.sleep(30)
            return

        live_status['phase'] = 'running'
        print(f'🚀 الانطلاق من الرابط [{i + 1}/{total}] بتوقيت {WAIT_SECONDS}s صارم', flush=True)

        while i < total and not stop_requested:
            now = time.time()
            next_allowed_at = float(state.get('next_allowed_at', 0.0))
            live_status['next_allowed_at'] = next_allowed_at
            if next_allowed_at > now:
                gap = next_allowed_at - now
                live_status['phase'] = 'cooldown_wait'
                print(f'🛡️ انتظار التهدئة المتبقية ({gap:.1f}s)...', flush=True)
                if not await interruptible_sleep(gap):
                    break

            if stop_requested:
                break

            tiny_url = all_links[i]
            live_status['phase'] = 'processing_link'
            live_status['current_link'] = f'[{i + 1}/{total}] {tiny_url}'
            print(f'\n[{i + 1}/{total}] 🔗 جاري تخطي: {tiny_url}', flush=True)

            final_link, error = bypass_tinyurl(tiny_url)
            if not final_link:
                print(f'    ❌ فشل تخطي الرابط ({error}) — تسجيله وتخطيه.', flush=True)
                state.setdefault('failed_links', []).append(
                    {'index': i + 1, 'url': tiny_url, 'reason': str(error)}
                )
                i += 1
                state['processed_count'] = i
                live_status['processed'] = i
                atomic_save_local(state)
                cloud_msg_id = await save_cloud_state(client, state, cloud_msg_id)
                continue

            print(f'    ✅ تم التخطي: {final_link}', flush=True)

            delivered = False
            for attempt in range(1, MAX_SEND_RETRIES + 1):
                if stop_requested:
                    break
                ok, cooldown_s = await send_and_wait_reply(client, me.id, final_link)
                state['last_sent_at'] = time.time()
                state['next_allowed_at'] = time.time() + cooldown_s
                live_status['next_allowed_at'] = state['next_allowed_at']
                atomic_save_local(state)
                cloud_msg_id = await save_cloud_state(client, state, cloud_msg_id)

                if ok:
                    delivered = True
                    break

                if attempt < MAX_SEND_RETRIES and not stop_requested:
                    live_status['phase'] = 'retry_cooldown'
                    if not await interruptible_sleep(cooldown_s):
                        break

            if stop_requested and not delivered:
                break

            if not delivered:
                state.setdefault('failed_links', []).append(
                    {'index': i + 1, 'url': tiny_url, 'reason': 'bot_no_reply'}
                )

            i += 1
            state['processed_count'] = i
            live_status['processed'] = i
            live_status['last_update'] = time.time()
            atomic_save_local(state)
            cloud_msg_id = await save_cloud_state(client, state, cloud_msg_id)

            if i < total and not stop_requested:
                live_status['phase'] = 'cooldown_wait'
                rem_wait = max(0.0, float(state['next_allowed_at']) - time.time())
                print(f'    ⏱️ تهدئة أمان {int(round(rem_wait))} ثانية قبل الرابط التالي...', flush=True)
                if not await interruptible_sleep(rem_wait):
                    break

        if i >= total:
            live_status['phase'] = 'completed_all_links'
            print(f'\n🎉 تم الانتهاء من جميع الروابط ({i}/{total}) بنجاح!', flush=True)
            while not stop_requested:
                await asyncio.sleep(30)

    except AuthKeyDuplicatedError:
        live_status['phase'] = 'error: session_used_in_two_places'
        print('❌ الجلسة مفتوحة في مكانين بنفس اللحظة! أغلق أي نسخة أخرى.', flush=True)
    finally:
        await client.disconnect()
        print('👋 تم إغلاق اتصال تيليجرام بأمان.', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
