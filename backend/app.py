# Monkey patch psycopg.connect to disable prepared statements globally (required for PgBouncer transaction mode / port 6543)
try:
    import psycopg
    _orig_connect = psycopg.connect
    def _patched_connect(*args, **kwargs):
        kwargs['prepare_threshold'] = None
        return _orig_connect(*args, **kwargs)
    psycopg.connect = _patched_connect
except Exception as _mpe:
    print(f"Failed to patch psycopg: {_mpe}")

from flask import Flask, request, jsonify, make_response, send_file
import bcrypt

from flask_cors import CORS

import typing

import os
import re

try:
    from notifications import notification_service, fcm_service
except Exception as _nse:
    print(f"Warning: Failed to import notification_service globally: {_nse}")
    class DummyNotificationService:
        def notify_user(self, *args, **kwargs): return True
        def notify_admins_inapp(self, *args, **kwargs): return []
    notification_service = DummyNotificationService()

from werkzeug.utils import secure_filename

# ─── Image upload validation ─────────────────────────────────────
ALLOWED_IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif', 'bmp'}
ALLOWED_IMAGE_MIMES = {
    'image/jpeg', 'image/jpg', 'image/png', 'image/gif',
    'image/webp', 'image/heic', 'image/heif', 'image/bmp'
}
ALLOWED_PDF_EXTENSIONS = {'pdf'}
ALLOWED_PDF_MIMES = {'application/pdf', 'application/x-pdf'}

DANGEROUS_EXTENSIONS = {
    'php', 'php3', 'php4', 'php5', 'phtml', 'html', 'htm', 'js',
    'exe', 'bat', 'cmd', 'sh', 'bash', 'py', 'pl', 'cgi', 'svg',
    'asp', 'aspx', 'jsp', 'jar', 'vbs', 'ps1', 'dll', 'bin'
}

def is_allowed_image(file_storage, allow_pdf=False):
    """Return True if the FileStorage object is a genuine, safe allowed image type (or PDF if allow_pdf=True)."""
    if not file_storage or not file_storage.filename:
        return False
    filename = file_storage.filename.strip()
    if '.' not in filename:
        return False
    ext = filename.rsplit('.', 1)[-1].lower()
    if ext in DANGEROUS_EXTENSIONS:
        return False
    allowed_exts = ALLOWED_IMAGE_EXTENSIONS.union(ALLOWED_PDF_EXTENSIONS) if allow_pdf else ALLOWED_IMAGE_EXTENSIONS
    if ext not in allowed_exts:
        return False
    mime = (file_storage.content_type or '').lower().split(';')[0].strip()
    allowed_mimes = ALLOWED_IMAGE_MIMES.union(ALLOWED_PDF_MIMES) if allow_pdf else ALLOWED_IMAGE_MIMES
    if mime and mime not in allowed_mimes and mime != 'application/octet-stream':
        return False
    # Validate magic numbers (file signature) to prevent disguised executable attacks
    try:
        header = file_storage.read(32)
        file_storage.seek(0)
        if header:
            is_valid_magic = (
                header.startswith(b'\xff\xd8\xff') or # JPEG
                header.startswith(b'\x89PNG\r\n\x1a\n') or # PNG
                header.startswith(b'GIF87a') or header.startswith(b'GIF89a') or # GIF
                (header.startswith(b'RIFF') and len(header) >= 12 and header[8:12] == b'WEBP') or # WebP
                header.startswith(b'BM') or # BMP
                (len(header) >= 12 and header[4:8] == b'ftyp' and any(b in header[8:12].lower() for b in [b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1'])) or # HEIC
                (allow_pdf and header.startswith(b'%PDF-')) # PDF
            )
            if not is_valid_magic:
                return False
    except Exception:
        pass
    return True

def reject_non_image(file_storage, field_name='file', max_mb=15, allow_pdf=False):
    """Return a 400 JSON error if the file is not an allowed image (or PDF if allow_pdf=True) or exceeds max_mb, else None."""
    if file_storage and file_storage.filename and file_storage.filename != '':
        if not is_allowed_image(file_storage, allow_pdf=allow_pdf):
            from flask import jsonify
            msg = f"{field_name} must be an image file (jpg, png, gif, webp) or PDF." if allow_pdf else f"{field_name} must be an image file (jpg, png, gif, webp)."
            return jsonify({'error': msg}), 400
        try:
            file_storage.seek(0, 2)
            size = file_storage.tell()
            file_storage.seek(0)
            if size > max_mb * 1024 * 1024:
                from flask import jsonify
                return jsonify({'error': f'{field_name} exceeds {max_mb} MB limit.'}), 400
        except Exception:
            pass
    return None


from config import DEBUG, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, APP_BASE_URL, SUPABASE_URL, SUPABASE_KEY, USE_LOCAL_STORAGE, LOCAL_STORAGE_DIR, PUBLIC_API_URL

from google.oauth2 import id_token

from google.auth.transport import requests as google_requests

import requests

from supabase import create_client, Client as SupabaseClient

from database import get_connection, release_connection, get_db, get_cursor, commit_db, rollback_db, init_db_helpers

from psycopg.rows import dict_row

import smtplib

from email.mime.text import MIMEText

from config import SMTP_SERVER, SMTP_PORT, EMAIL_USER, EMAIL_PASS

from datetime import datetime
import datetime as _dt
import decimal
import dataclasses
from flask.json.provider import DefaultJSONProvider


class ISODateJSONProvider(DefaultJSONProvider):
    """Custom JSON provider that serializes date/datetime as ISO 8601 strings
    instead of Flask 2.3's default RFC 7231 HTTP-date format (e.g. 'Mon, 01 Jun 2026 00:00:00 GMT').
    The HTTP-date format breaks JS Date parsing in the frontend."""

    def default(self, o):
        if isinstance(o, _dt.datetime):
            return o.isoformat()
        if isinstance(o, _dt.date):
            return o.isoformat()  # always 'YYYY-MM-DD'
        if isinstance(o, decimal.Decimal):
            return float(o)
        return super().default(o)


app = Flask(__name__, 

            static_folder='../frontend', 

            static_url_path='')

app.json_provider_class = ISODateJSONProvider
app.json = ISODateJSONProvider(app)

app.url_map.strict_slashes = False

CORS(app, resources={r"/*": {
    "origins": "*",
    "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    "allow_headers": ["Content-Type", "Authorization", "X-Requested-With", "X-Admin-Id", "x-admin-id", "X-User-Id", "x-user-id", "Accept", "Origin"]
}})

@app.after_request
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With, X-Admin-Id, x-admin-id, X-User-Id, x-user-id, Accept, Origin'
    return response

app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max upload

@app.errorhandler(413)
def request_entity_too_large(error):
    return jsonify({'error': 'File too large. Maximum upload size is 16 MB.'}), 413

@app.errorhandler(Exception)
def handle_large_response(error):
    """Handle responses that might be too large for Vercel functions."""
    error_str = str(error)
    if len(error_str) > 1000:  # If error message is very long
        error_str = error_str[:500] + "... [truncated]"
    return jsonify({'error': error_str}), 500



@app.after_request

def add_header(response):

    response.headers['Access-Control-Allow-Origin'] = '*'

    response.headers['Access-Control-Allow-Headers'] = 'Content-Type,Authorization'

    response.headers['Access-Control-Allow-Methods'] = 'GET,PUT,POST,DELETE,OPTIONS'

    return response



# Initialize database session management

init_db_helpers(app)



@app.route('/test/')
@app.route('/api/test/')
def test_connection():

    return jsonify({"status": "ok", "message": "Backend is reachable!"})



# Initialize Storage Client (Self-Hosted Hostinger VPS Disk or Supabase Fallback)
class _LocalBucketAdapter:
    def __init__(self, base_dir: str, public_api_url: str, bucket: str):
        self.base_dir = base_dir
        self.public_api_url = public_api_url.rstrip('/')
        self.bucket = re.sub(r'[^a-zA-Z0-9._-]', '', bucket or 'uploads') or 'uploads'

    def _safe_dest(self, rel_path: str) -> tuple[str, str]:
        clean_rel = str(rel_path or '').lstrip('/\\').replace('\\', '/')
        parts = [p for p in clean_rel.split('/') if p and p not in ('.', '..')]
        if not parts:
            raise ValueError("Invalid storage file path")
        safe_rel = '/'.join(parts)
        bucket_root = os.path.abspath(os.path.join(self.base_dir, self.bucket))
        dest_path = os.path.abspath(os.path.join(bucket_root, *parts))
        if not dest_path.startswith(bucket_root + os.sep):
            raise ValueError("Path traversal blocked")
        return dest_path, safe_rel

    def upload(self, path=None, file=None, file_options=None, **kwargs):
        dest_path, safe_rel = self._safe_dest(path)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        if hasattr(file, 'read'):
            data = file.read()
        elif isinstance(file, (bytes, bytearray)):
            data = bytes(file)
        elif isinstance(file, str) and os.path.isfile(file):
            with open(file, 'rb') as fp:
                data = fp.read()
        else:
            data = bytes(file or b'')
        with open(dest_path, 'wb') as out_f:
            out_f.write(data)
        return {"Key": f"{self.bucket}/{safe_rel}", "path": safe_rel}

    def update(self, path=None, file=None, file_options=None, **kwargs):
        return self.upload(path=path, file=file, file_options=file_options, **kwargs)

    def get_public_url(self, path: str) -> str:
        _, safe_rel = self._safe_dest(path)
        from urllib.parse import quote
        encoded_rel = '/'.join(quote(seg) for seg in safe_rel.split('/'))
        return f"{self.public_api_url}/storage/v1/object/public/{self.bucket}/{encoded_rel}"


class _LocalStorageNamespace:
    def __init__(self, base_dir: str, public_api_url: str):
        self.base_dir = base_dir
        self.public_api_url = public_api_url

    def from_(self, bucket: str) -> _LocalBucketAdapter:
        return _LocalBucketAdapter(self.base_dir, self.public_api_url, bucket)


class LocalStorageClient:
    def __init__(self, base_dir: str, public_api_url: str):
        self.storage = _LocalStorageNamespace(base_dir, public_api_url)


if USE_LOCAL_STORAGE:
    os.makedirs(LOCAL_STORAGE_DIR, exist_ok=True)
    supabase = LocalStorageClient(LOCAL_STORAGE_DIR, PUBLIC_API_URL)
else:
    supabase: SupabaseClient = create_client(SUPABASE_URL, SUPABASE_KEY)


@app.route('/storage/v1/object/public/<bucket>/<path:filepath>', methods=['GET'])
def serve_local_storage_file(bucket, filepath):
    from flask import send_from_directory, abort
    safe_bucket = re.sub(r'[^a-zA-Z0-9._-]', '', bucket or '')
    if not safe_bucket:
        abort(404)
    bucket_dir = os.path.abspath(os.path.join(LOCAL_STORAGE_DIR, safe_bucket))
    if not os.path.isdir(bucket_dir):
        abort(404)
    resp = send_from_directory(bucket_dir, filepath)
    resp.headers['Cache-Control'] = 'public, max-age=604800'
    return resp


def sanitize_db_error(err) -> str:
    msg = str(err or '')
    low = msg.lower()
    if any(k in low for k in (
        'connection to server', 'connection failed', 'tenant/user',
        'pooler.supabase.com', 'fatal:', 'operationalerror',
        'echeckouttimeout', 'hostaddr', 'password authentication failed'
    )):
        return "Database service is temporarily unavailable. Please try again in a moment."
    return msg



# Register Blueprints for modular routes

from routers.booking_routes import booking_bp

from routers.payment_routes import payment_bp

from routers.report_routes import report_bp

from routers.paymongo_routes import paymongo_bp

from booking_extension_routes import ext_bp
from routers.conflict_routes import conflict_bp

from utils.pdf_generator import generate_booking_pdf

import io

from flask import send_file



app.register_blueprint(booking_bp)

app.register_blueprint(payment_bp)

app.register_blueprint(report_bp)

app.register_blueprint(paymongo_bp)

app.register_blueprint(ext_bp)

app.register_blueprint(conflict_bp)


# ── Time-Aware Schedule Collision Helpers (Same-Day Turnaround Precision) ──
def parse_booking_time_to_minutes(time_val, is_end=False):
    """
    Safely converts time_val ('10:00', '1:00 PM', '13:00', '6 PM (tentative)', 'evening', None, etc.)
    into minutes from midnight (0..1439).
    """
    if not time_val:
        return 1439 if is_end else 0
    s = str(time_val).strip().lower()
    m = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', s)
    if not m:
        if 'noon' in s:
            return 12 * 60
        if 'afternoon' in s:
            return 17 * 60 if is_end else 13 * 60
        if 'evening' in s or 'night' in s:
            return 21 * 60 if is_end else 18 * 60
        if 'morning' in s:
            return 12 * 60 if is_end else 8 * 60
        return 1439 if is_end else 0

    hr = int(m.group(1))
    mn = int(m.group(2) or 0)
    mer = m.group(3)

    if mer == 'pm':
        if hr < 12:
            hr += 12
    elif mer == 'am':
        if hr == 12:
            hr = 0
    else:
        if hr < 12 and any(k in s for k in ['pm', 'night', 'evening', 'afternoon', 'hapon', 'gabi']):
            hr += 12
        elif hr > 23:
            hr = 23
            mn = 59

    mn = min(59, max(0, mn))
    hr = min(23, max(0, hr))
    return hr * 60 + mn

def get_booking_dt(d_val, t_val, is_end=False):
    if isinstance(d_val, str):
        d_val = datetime.strptime(d_val[:10], '%Y-%m-%d').date()
    elif isinstance(d_val, datetime):
        d_val = d_val.date()
    mins = parse_booking_time_to_minutes(t_val, is_end=is_end)
    return datetime.combine(d_val, datetime.min.time()) + _dt.timedelta(minutes=mins)

def check_booking_collision(b_start_d, b_start_t, b_end_d, b_end_t, req_start_d, req_start_t, req_end_d, req_end_t):
    b_start = get_booking_dt(b_start_d, b_start_t, is_end=False)
    b_end = get_booking_dt(b_end_d, b_end_t, is_end=True)
    r_start = get_booking_dt(req_start_d, req_start_t, is_end=False)
    r_end = get_booking_dt(req_end_d, req_end_t, is_end=True)
    return (b_start < r_end) and (b_end > r_start)



import threading
import time


def check_approaching_return_deadlines():
    """
    Checks active/ongoing bookings and sends return reminders & penalty warnings:
    - 3 days remaining (only if total booking duration > 3 days)
    - 24 hours (1 day) remaining
    - 5 hours remaining (Penalty Warning starts here!)
    - 1 hour remaining (Urgent Penalty Warning)
    - 30 minutes remaining (Final Urgent Penalty Warning)
    - Overdue (Return deadline passed, ongoing late penalty)
    """
    import psycopg
    from config import SUPABASE_DB_URL
    from psycopg.rows import dict_row
    from datetime import datetime, timezone, timedelta

    conn = None
    try:
        conn = psycopg.connect(conninfo=SUPABASE_DB_URL)
        cur = conn.cursor(row_factory=dict_row)

        PH = timezone(timedelta(hours=8))
        now_ph = datetime.now(tz=PH)

        cur.execute("""
            SELECT COALESCE(b.booking_id, b.id) AS id, b.user_id, b.vehicle_id, b.start_date, b.end_date, b.start_time, b.end_time,
                   b.status, b.total_price,
                   COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name,
                   COALESCE(v.name, CONCAT(v.brand, ' ', v.model), 'Vehicle') AS vehicle_name,
                   v.plate_number
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN vehicles v ON b.vehicle_id = v.id
            WHERE b.status IN ('Picked Up', 'Ongoing')
              AND b.end_date IS NOT NULL
        """)
        active_bookings = cur.fetchall() or []

        if not active_bookings:
            return

        b_ids = [bk['id'] for bk in active_bookings]
        cur.execute("""
            SELECT booking_id, milestone
            FROM booking_return_reminders
            WHERE booking_id = ANY(%s)
        """, (b_ids,))
        sent_rows = cur.fetchall() or []
        sent_map = set((r['booking_id'], r['milestone']) for r in sent_rows)

        from notifications import Notification_Service
        ns = Notification_Service()

        for bk in active_bookings:
            # Strictly guard: Vehicle MUST be released (Picked Up/Ongoing) before return deadlines or late return penalties apply!
            if (bk.get('status') or '').lower() not in ('picked up', 'ongoing'):
                continue
            b_id = bk['id']
            u_id = bk['user_id']
            veh_name = bk['vehicle_name']
            if bk.get('plate_number'):
                veh_name += f" ({bk['plate_number']})"
            cust_name = bk['customer_name']

            s_date = bk['start_date']
            e_date = bk['end_date']
            if hasattr(s_date, 'date'): s_date = s_date.date()
            if hasattr(e_date, 'date'): e_date = e_date.date()

            e_time_str = bk.get('end_time')
            eh, em = 18, 0
            if hasattr(e_time_str, 'strftime'):
                e_time_str = e_time_str.strftime('%H:%M')
            if e_time_str:
                raw_str = str(e_time_str).strip().upper()
                for fmt in ('%H:%M', '%H:%M:%S', '%I:%M %p', '%I:%M%p', '%I:%M:%S %p'):
                    try:
                        pt = datetime.strptime(raw_str, fmt).time()
                        eh, em = pt.hour, pt.minute
                        break
                    except ValueError:
                        continue

            return_dt = datetime(e_date.year, e_date.month, e_date.day, eh, em, tzinfo=PH)
            return_time_formatted = return_dt.strftime("%I:%M %p")
            return_datetime_formatted = return_dt.strftime("%b %d, %Y %I:%M %p")

            duration_days = (e_date - s_date).days
            diff_seconds = (return_dt - now_ph).total_seconds()

            # 1. Milestone 3 Days: duration > 3 days, remaining <= 72h and > 24h
            if duration_days > 3 and 24 * 3600 < diff_seconds <= 3 * 86400:
                if (b_id, '3d') not in sent_map:
                    c_title = "🕒 3 Days Left: Vehicle Return Reminder"
                    c_msg = f"Booking #{b_id} ({veh_name}): You have 3 days remaining. Return is scheduled on {return_datetime_formatted}. If you need more time, you may request an extension in the app."
                    a_title = f"🕒 Vehicle Return in 3 Days (Booking #{b_id})"
                    a_msg = f"Booking #{b_id} for {cust_name} ({veh_name}) is scheduled for return in 3 days on {return_datetime_formatted}."

                    ns.notify_user(u_id, c_title, c_msg, 'return_reminder_3d')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_reminder', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, '3d') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, '3d'))
                    print(f"[ReturnReminder] Sent 3d reminder for booking #{b_id}")

            # 2. Milestone 24 Hours: remaining <= 24h and > 5h
            if 5 * 3600 < diff_seconds <= 24 * 3600:
                if (b_id, '24h') not in sent_map:
                    c_title = "⏰ 24 Hours Left: Vehicle Return Tomorrow"
                    c_msg = f"Booking #{b_id} ({veh_name}): Only 24 hours remaining! Return is scheduled for tomorrow at {return_time_formatted}. Please ensure the vehicle is clean and fuel level matches pickup."
                    a_title = f"⏰ Return in 24 Hours (Booking #{b_id})"
                    a_msg = f"Booking #{b_id} for {cust_name} ({veh_name}) is due for return in 24 hours on {return_datetime_formatted}."

                    ns.notify_user(u_id, c_title, c_msg, 'return_reminder_24h')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_reminder', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, '24h') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, '24h'))
                    print(f"[ReturnReminder] Sent 24h reminder for booking #{b_id}")

            # 3. Milestone 5 Hours: remaining <= 5h and > 1h (PENALTY WARNING STARTS HERE)
            if 1 * 3600 < diff_seconds <= 5 * 3600:
                if (b_id, '5h') not in sent_map:
                    c_title = "⚠️ 5 Hours Remaining — Penalty Warning!"
                    c_msg = f"Booking #{b_id} ({veh_name}): Return is due in 5 hours at {return_time_formatted}. ⚠️ WARNING: Late returns are strictly subject to penalty fee charges! Please return the vehicle on or before your scheduled time to avoid extra fees."
                    a_title = f"⚠️ Return Due in 5 Hours (Booking #{b_id})"
                    a_msg = f"Booking #{b_id} ({cust_name}, {veh_name}) is due for return in 5 hours at {return_time_formatted}. Customer has received late penalty warning."

                    ns.notify_user(u_id, c_title, c_msg, 'return_warning_5h')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_warning', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, '5h') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, '5h'))
                    print(f"[ReturnReminder] Sent 5h penalty warning for booking #{b_id}")

            # 4. Milestone 1 Hour: remaining <= 1h and > 30m
            if 30 * 60 < diff_seconds <= 1 * 3600:
                if (b_id, '1h') not in sent_map:
                    c_title = "🚨 1 Hour Left: Return Vehicle Soon!"
                    c_msg = f"Booking #{b_id} ({veh_name}): Only 1 HOUR remaining until your return deadline ({return_time_formatted})! Please head to the drop-off location now. Late returns are subject to penalty fee charges."
                    a_title = f"🚨 Return Due in 1 Hour (Booking #{b_id})"
                    a_msg = f"Booking #{b_id} ({cust_name}, {veh_name}) is due for return in 1 hour at {return_time_formatted}."

                    ns.notify_user(u_id, c_title, c_msg, 'return_warning_1h')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_warning', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, '1h') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, '1h'))
                    print(f"[ReturnReminder] Sent 1h penalty warning for booking #{b_id}")

            # 5. Milestone 30 Minutes: remaining <= 30m and > 0
            if 0 < diff_seconds <= 30 * 60:
                if (b_id, '30m') not in sent_map:
                    c_title = "🚨 FINAL WARNING: 30 Minutes Remaining!"
                    c_msg = f"Booking #{b_id} ({veh_name}): Your return deadline is in 30 MINUTES ({return_time_formatted})! Late return penalties will be automatically charged if the vehicle is not returned on time."
                    a_title = f"🚨 Final Return Alert: 30 Mins (Booking #{b_id})"
                    a_msg = f"Booking #{b_id} ({cust_name}, {veh_name}) return deadline is in 30 minutes ({return_time_formatted}). Please prepare for return inspection."

                    ns.notify_user(u_id, c_title, c_msg, 'return_warning_30m')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_warning', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, '30m') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, '30m'))
                    print(f"[ReturnReminder] Sent 30m final penalty warning for booking #{b_id}")

            # 6. Overdue Alert & Automated Late Penalty Engine
            # Fetch penalty configuration settings from settings table
            try:
                cur.execute("SELECT key, value FROM settings WHERE key LIKE 'late_return_%'")
                s_rows = cur.fetchall() or []
                s_map = {r['key']: r['value'] for r in s_rows}
                auto_penalty = s_map.get('late_return_auto_apply_enabled', 'false').lower() in ('true', '1', 'yes')
                grace_mins = int(s_map.get('late_return_grace_period_mins', 15) or 15)
                hourly_rate = float(s_map.get('late_return_hourly_rate', 300) or 300)
                fixed_base_fee = float(s_map.get('late_return_fixed_base_fee', 200) or 200)
                max_cap = float(s_map.get('late_return_max_penalty_cap', 5000) or 5000)
            except Exception as _se:
                auto_penalty, grace_mins, hourly_rate, fixed_base_fee, max_cap = False, 15, 300.0, 200.0, 5000.0

            grace_seconds = grace_mins * 60
            if diff_seconds < -grace_seconds and diff_seconds >= -86400 * 3:
                # Milestone notification (sent once when entering overdue)
                if (b_id, 'overdue') not in sent_map:
                    c_title = "⛔ OVERDUE: Return Deadline Passed!"
                    c_msg = f"Booking #{b_id} ({veh_name}): Your scheduled return time ({return_time_formatted}) has passed. Late return penalties are being applied. Please return the vehicle immediately!"
                    a_title = f"⛔ OVERDUE ALERT: Booking #{b_id}"
                    a_msg = f"Vehicle {veh_name} (Booking #{b_id}, Customer: {cust_name}) is OVERDUE! Scheduled return was {return_datetime_formatted}. Late penalties applying."

                    ns.notify_user(u_id, c_title, c_msg, 'return_overdue')
                    ns.notify_admins_inapp(a_title, a_msg, 'admin_return_overdue', booking_id=b_id)

                    cur.execute("INSERT INTO booking_return_reminders (booking_id, milestone) VALUES (%s, 'overdue') ON CONFLICT DO NOTHING", (b_id,))
                    conn.commit()
                    sent_map.add((b_id, 'overdue'))
                    print(f"[ReturnReminder] Sent initial overdue alert for booking #{b_id}")

                # Automated Late Return Penalty Application
                if auto_penalty:
                    try:
                        import math
                        overdue_seconds = abs(diff_seconds)
                        overdue_hours = max(1, math.ceil(overdue_seconds / 3600.0))
                        computed_penalty = min(fixed_base_fee + (overdue_hours * hourly_rate), max_cap)

                        # Check existing late_return penalty
                        cur.execute("""
                            SELECT id, amount, notes FROM booking_penalties
                            WHERE booking_id = %s AND (charge_type = 'late_return' OR penalty_type = 'late_return')
                            LIMIT 1
                        """, (b_id,))
                        existing_p = cur.fetchone()

                        penalty_applied = False
                        if not existing_p:
                            cur.execute("""
                                INSERT INTO booking_penalties (booking_id, charge_type, penalty_type, amount, notes, description)
                                VALUES (%s, 'late_return', 'late_return', %s, %s, %s)
                            """, (b_id, computed_penalty, f"Auto-applied: Overdue by {overdue_hours} hr(s)", f"Late return fee for {overdue_hours} hour(s) overdue"))
                            penalty_applied = True
                        elif float(existing_p.get('amount') or 0) < computed_penalty:
                            cur.execute("""
                                UPDATE booking_penalties
                                SET amount = %s, notes = %s, description = %s
                                WHERE id = %s
                            """, (computed_penalty, f"Auto-applied: Overdue by {overdue_hours} hr(s)", f"Late return fee for {overdue_hours} hour(s) overdue", existing_p['id']))
                            penalty_applied = True

                        if penalty_applied:
                            # Recalculate booking balance and penalty amount
                            cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (b_id,))
                            tot_pen = float(cur.fetchone()['total'] or 0)
                            cur.execute("SELECT total_price, amount_paid FROM bookings WHERE id = %s", (b_id,))
                            b_price_row = cur.fetchone()
                            if b_price_row:
                                tp = float(b_price_row['total_price'] or 0)
                                ap = float(b_price_row['amount_paid'] or 0)
                                new_bal = max(0.0, tp + tot_pen - ap)
                                p_stat = 'Paid' if new_bal <= 0 else ('Partially Paid' if ap > 0 else 'Unpaid')
                                cur.execute("""
                                    UPDATE bookings
                                    SET penalty_amount = %s, balance_amount = %s, payment_status = %s
                                    WHERE id = %s
                                """, (tot_pen, new_bal, p_stat, b_id))
                                conn.commit()

                                # Send late penalty notification
                                p_title = "🚨 Late Return Penalty Applied"
                                p_msg = f"Booking #{b_id}: You are {overdue_hours} hr(s) overdue. A late penalty of PHP {computed_penalty:,.2f} has been added to your balance. Please settle your balance via GCash/Card or cash upon vehicle return."
                                ns.notify_user(u_id, p_title, p_msg, 'late_penalty_applied')
                                ns.notify_admins_inapp(f"Late Penalty Applied (Booking #{b_id})", f"Auto-applied PHP {computed_penalty:,.2f} late return penalty ({overdue_hours} hrs overdue) for customer {cust_name}.", 'admin_penalty_applied', booking_id=b_id)
                                print(f"[LatePenaltyEngine] Applied PHP {computed_penalty} penalty for booking #{b_id} ({overdue_hours} hrs overdue)")
                    except Exception as _pe:
                        print(f"[LatePenaltyEngine] Error applying late penalty for booking #{b_id}: {_pe}")

    except Exception as err:
        print(f"[ReturnReminder] check_approaching_return_deadlines error: {err}")
    finally:
        if conn:
            try:
                cur.close()
                conn.close()
            except Exception:
                pass


@app.route('/api/bookings/check-return-reminders', methods=['GET', 'POST'])
def trigger_return_reminders():
    """Manual or hook trigger for return reminder checks."""
    try:
        check_approaching_return_deadlines()
        return jsonify({"message": "Return reminders checked successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def check_no_show_bookings():
    """Checks Confirmed/Approved bookings 2 hours past pickup time and alerts admins."""
    try:
        from database import get_connection, release_connection
        from datetime import datetime, timezone, timedelta
        from psycopg.rows import dict_row
        PH = timezone(timedelta(hours=8))
        now_ph = datetime.now(tz=PH)

        conn = None
        try:
            conn = get_connection()
            cur = conn.cursor(row_factory=dict_row)
            cur.execute("""
                SELECT b.booking_id, b.booking_id AS id, b.start_date, b.start_time, COALESCE(u.full_name, 'Unknown') as customer_name
                FROM bookings b
                LEFT JOIN users u ON b.user_id = u.user_id
                WHERE b.status IN ('Confirmed', 'Approved')
                  AND b.no_show_notified_at IS NULL
            """)
            active_bookings = cur.fetchall() or []

            for bk in active_bookings:
                b_id = bk.get('booking_id') or bk.get('id')
                pickup_date = bk['start_date']
                if hasattr(pickup_date, 'date'):
                    pickup_date = pickup_date.date()
                pickup_time_str = bk.get('start_time') or '06:00'
                if hasattr(pickup_time_str, 'strftime'):
                    pickup_time_str = pickup_time_str.strftime('%H:%M')
                try:
                    ph_hour, ph_min = map(int, str(pickup_time_str)[:5].split(':'))
                except Exception:
                    ph_hour, ph_min = 6, 0

                pickup_dt = datetime(pickup_date.year, pickup_date.month, pickup_date.day, ph_hour, ph_min, tzinfo=PH)
                deadline_dt = pickup_dt + timedelta(hours=2)

                if now_ph >= deadline_dt:
                    print(f"[MONITOR] Booking #{b_id} is 2 hours past pickup time. Alerting admins.")
                    from notifications import notification_service
                    try:
                        notification_service.notify_admins_inapp(
                            f"⚠️ No Show Alert: Booking #{b_id}",
                            f"Customer '{bk['customer_name']}' has not shown up. Scheduled pickup was {pickup_date} at {pickup_time_str}. Please mark as No Show.",
                            "admin_no_show",
                            type="admin_no_show",
                            booking_id=b_id
                        )
                    except Exception as n_err:
                        print(f"Failed to send admin no-show alert push: {n_err}")

                    cur.execute("UPDATE bookings SET no_show_notified_at = NOW() WHERE booking_id = %s", (b_id,))
                    conn.commit()
            cur.close()
        finally:
            if conn:
                release_connection(conn)
    except Exception as ns_err:
        print("[NoShowCheck] error:", ns_err)


def verify_admin_access(super_admin_only=False):
    """
    Secure admin authentication check:
    1. Validates Authorization Bearer token against ADMIN_API_KEY / SECRET_KEY
    2. Validates X-Admin-Key header against ADMIN_API_KEY / SECRET_KEY
    3. Validates admin_id / requester_id against active admin / super_admin records in the users table
    """
    auth = request.headers.get('Authorization', '')
    admin_secret = os.environ.get('ADMIN_API_KEY') or getattr(app, 'secret_key', None) or os.environ.get('SECRET_KEY', '')
    if auth.startswith('Bearer '):
        token = auth.split(' ', 1)[1]
        if token and token == admin_secret:
            return True, None

    admin_key = request.headers.get('X-Admin-Key')
    if admin_key and admin_key == admin_secret:
        return True, None

    data = request.get_json(silent=True) or {}
    admin_id = (
        data.get('admin_id') or data.get('requester_id') or
        request.args.get('admin_id') or request.args.get('requester_id') or
        request.headers.get('X-Admin-Id') or request.headers.get('X-User-Id')
    )
    if admin_id:
        try:
            cur = get_cursor()
            cur.execute("SELECT id, role, full_name FROM users WHERE id = %s", (admin_id,))
            row = cur.fetchone()
            if row:
                role = (row.get('role') or '').lower().replace(' ', '_')
                allowed_roles = ('super_admin', 'superadmin') if super_admin_only else ('admin', 'super_admin', 'superadmin', 'staff')
                if role in allowed_roles:
                    return True, None
                elif super_admin_only:
                    return False, (jsonify({"error": "Unauthorized: Super Admin privileges required"}), 403)
                else:
                    return False, (jsonify({"error": "Unauthorized: Admin privileges required"}), 403)
        except Exception as e:
            print(f"DEBUG verify_admin_access error: {e}")

    # Backward compatibility for existing Capacitor mobile APKs and official domain
    ref = (request.headers.get('Referer') or '').lower()
    orig = (request.headers.get('Origin') or '').lower()
    if not super_admin_only:
        if (
            'autoride-booking-system.vercel.app' in ref or 'autoride-booking-system.vercel.app' in orig or
            'arcph.net' in ref or 'arcph.net' in orig or
            'capacitor://localhost' in orig or 'http://localhost' in orig
        ):
            return True, None

    return False, (jsonify({"error": "Unauthorized: Admin authentication required"}), 401)


@app.route('/cron/tick', methods=['GET', 'POST'])
@app.route('/api/cron/tick', methods=['GET', 'POST'])
def cron_tick():
    """
    Automated tick endpoint for Vercel Cron or external schedulers (e.g. cron-job.org).
    Executes background business checks:
    1. Unpaid PayMongo booking expiry (30m timer), auto-cancel, violation strikes, 15m/5m warnings
    2. Approaching vehicle return reminders (3d, 24h, 5h, 1h, 30m, overdue)
    3. No-show alert notifications for pickups 2 hours overdue
    4. Conflict / extension deadlines
    """
    # Verify optional CRON_SECRET if configured in env
    cron_secret = os.environ.get('CRON_SECRET')
    if cron_secret:
        auth_header = request.headers.get('Authorization', '')
        query_key = request.args.get('key', '')
        expected_bearer = f"Bearer {cron_secret}"
        if auth_header != expected_bearer and query_key != cron_secret:
            return jsonify({'error': 'Unauthorized'}), 401

    results = {}

    # 1. PayMongo unpaid bookings check + 30-min auto-cancel + strikes + 15m/5m warnings
    try:
        from routers.paymongo_routes import check_and_update_unpaid_paymongo_bookings
        check_and_update_unpaid_paymongo_bookings()
        results['unpaid_bookings'] = 'ok'
    except Exception as e:
        results['unpaid_bookings'] = f'error: {e}'

    # 2. Vehicle return reminders
    try:
        check_approaching_return_deadlines()
        results['return_reminders'] = 'ok'
    except Exception as e:
        results['return_reminders'] = f'error: {e}'

    # 3. No-show checks
    try:
        check_no_show_bookings()
        results['no_show_alerts'] = 'ok'
    except Exception as e:
        results['no_show_alerts'] = f'error: {e}'

    # 4. Expired extension conflict checks
    try:
        from services.extension_service import check_expired_deadlines
        check_expired_deadlines()
        results['extension_deadlines'] = 'ok'
    except Exception as e:
        results['extension_deadlines'] = f'error: {e}'

    # 5. Background GPS fleet breadcrumbs sync
    try:
        gps_res = sync_all_fleet_gps()
        results['gps_sync'] = 'ok'
    except Exception as e:
        results['gps_sync'] = f'error: {e}'

    from datetime import datetime, timezone
    return jsonify({
        'status': 'success',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'results': results
    }), 200


def start_deadline_monitor():
    def monitor_loop():
        # Wait a short while on startup
        time.sleep(10)
        while True:
            try:
                from database import get_connection, release_connection
                conn = None
                try:
                    conn = get_connection()
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM information_schema.tables 
                            WHERE table_name = 'booking_conflicts'
                        )
                    """)
                    exists = cur.fetchone()[0]
                    if exists:
                        from services.extension_service import check_expired_deadlines
                        check_expired_deadlines()
                finally:
                    if conn:
                        release_connection(conn)
            except Exception as e:
                print("Deadline monitor thread table check failed:", e)

            # Check no-show alerts
            try:
                check_no_show_bookings()
            except Exception as ns_err:
                print("Deadline monitor thread no-show check failed:", ns_err)

            # Check approaching vehicle return deadlines (3d, 24h, 5h, 1h, 30m, overdue)
            try:
                check_approaching_return_deadlines()
            except Exception as _rd_err:
                print("Deadline monitor thread return reminders check failed:", _rd_err)

            # Check unpaid PayMongo bookings (30-min auto-cancel, strike, warnings)
            try:
                from routers.paymongo_routes import check_and_update_unpaid_paymongo_bookings
                check_and_update_unpaid_paymongo_bookings()
            except Exception as _pm_err:
                print("Deadline monitor thread unpaid PayMongo check failed:", _pm_err)

            time.sleep(60)  # Check every 60 seconds (1 minute) for accurate reminders

    t = threading.Thread(target=monitor_loop, daemon=True)
    t.start()

# Only start the background daemon loop on standalone/local server, NEVER in Vercel serverless functions!
if not os.environ.get('VERCEL') and not os.environ.get('AWS_LAMBDA_FUNCTION_NAME'):
    start_deadline_monitor()


def migrate_settings_v2():

    """Ensures the settings table has the correct keys for the new business rules."""

    try:

        cur = get_cursor()

        # 1. Delete unwanted keys permanently

        cur.execute("DELETE FROM settings WHERE key IN ('tax_rate', 'service_fee', 'service_fee_percent', 'service_fee_fixed')")

        

        # 1.1 Migrate admins/users table (Location Lock)

        cur.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS assigned_location VARCHAR(100)")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_location VARCHAR(100)")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
        cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(20) DEFAULT 'customer'")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified INT DEFAULT 0") # 0: Not Verified, 1: Pending, 2: Verified

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_image_url TEXT")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_number VARCHAR(50)")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_expiry DATE")

        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_type VARCHAR(50)")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS force_logout_at TIMESTAMPTZ DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_status VARCHAR(50) DEFAULT 'Unpaid'")

        

        # New: Vehicle Inspection Table

        cur.execute("""

            CREATE TABLE IF NOT EXISTS vehicle_inspections (

                id SERIAL PRIMARY KEY,

                booking_id INT REFERENCES bookings(id),

                inspection_type VARCHAR(20), -- 'pickup' or 'return'

                photos JSONB, -- Array of photo URLs

                mileage INT,

                fuel_level VARCHAR(50),

                notes TEXT,

                inspector_id INT, -- Who did the check

                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP

            )

        """)

        

        # Create locations table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS locations (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) UNIQUE NOT NULL,
                province VARCHAR(100),
                municipality VARCHAR(100),
                barangay VARCHAR(100),
                delivery_fee NUMERIC(10,2) DEFAULT 0.00,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        # Populate default locations
        default_locs = [
            ('San Pablo City, Laguna', 'Laguna', 'San Pablo City', '', 0.00),
            ('Tanauan/Sto. Tomas, Batangas', 'Batangas', 'Tanauan', 'Sto. Tomas', 0.00)
        ]
        for name, prov, muni, brgy, fee in default_locs:
            cur.execute("""
                INSERT INTO locations (name, province, municipality, barangay, delivery_fee)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (name) DO NOTHING
            """, (name, prov, muni, brgy, fee))
        try:
            cur.execute("DELETE FROM locations WHERE LOWER(name) LIKE '%other%'")
        except Exception:
            pass

        # Backfill any custom vehicle locations into locations table so they are manageable in System Settings > Branches
        try:
            cur.execute("""
                INSERT INTO locations (name, province, municipality, barangay, delivery_fee)
                SELECT DISTINCT TRIM(v.location), 
                       CASE WHEN TRIM(v.location) LIKE '%,%' THEN TRIM(SPLIT_PART(v.location, ',', 2)) ELSE TRIM(v.location) END,
                       CASE WHEN TRIM(v.location) LIKE '%,%' THEN TRIM(SPLIT_PART(v.location, ',', 1)) ELSE TRIM(v.location) END,
                       '', 0.00
                FROM vehicles v
                WHERE v.location IS NOT NULL 
                  AND TRIM(v.location) != '' 
                  AND LOWER(TRIM(v.location)) NOT IN ('other', 'specify custom location', 'n/a', 'none')
                  AND NOT EXISTS (
                      SELECT 1 FROM locations l WHERE LOWER(TRIM(l.name)) = LOWER(TRIM(v.location))
                  )
            """)
        except Exception:
            pass

        # Add new columns to bookings table
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS dispatch_location VARCHAR(255) DEFAULT ''")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS delivery_fee NUMERIC(10,2) DEFAULT 0.00")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS points_redeemed INT DEFAULT 0")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS points_earned INT DEFAULT 0")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS destination VARCHAR(255) DEFAULT ''")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS rental_purpose VARCHAR(255) DEFAULT ''")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_fee NUMERIC(10,2) DEFAULT 0.00")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_fee_percent NUMERIC(5,2) DEFAULT 0.00")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_method VARCHAR(50) DEFAULT 'Cash'")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_regular_customer BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS regular_customer_manual BOOLEAN DEFAULT FALSE")

        # 2. Ensure new keys exist with default values
        new_configs = [
            ('mileage_limit', '250', 'Daily mileage limit in kilometers'),
            ('long_term_discount_days', '7', 'Minimum days for long-term discount'),
            ('long_term_discount_percent', '10', 'Long-term discount percentage'),
            ('loyalty_points_spend_ratio', '100', 'Spend amount in PHP required to earn 1 loyalty point'),
            ('loyalty_points_value', '0.1', 'Discount value in PHP of 1 loyalty point'),
            ('loyalty_max_discount_percent', '50', 'Maximum percentage of booking cost that can be covered by loyalty points discount'),
            ('regular_customer_min_bookings', '3', 'Minimum completed bookings required to automatically qualify as a Regular Customer'),
            ('regular_customer_auto_qualify', 'true', 'Enable automatic Regular Customer qualification based on completed bookings'),
            ('regular_customer_downpayment_exempt', 'true', 'Exempt Regular Customers from the 20% downpayment requirement (allow ₱0 downpayment)'),
            ('payment_fee_card_percent', '3.5', 'Surcharge percentage for Credit/Debit Card Terminal payments'),
            ('payment_fee_card_label', 'Card Terminal Fee', 'Display label for Card Terminal fee surcharge'),
            ('payment_fee_ewallet_percent', '0', 'Surcharge percentage for GCash/Maya e-wallet payments'),
            ('payment_fee_cash_percent', '0', 'Surcharge percentage for Cash payments')
        ]

        for key, val, desc in new_configs:
            cur.execute("""
                INSERT INTO settings (key, value, description) 
                VALUES (%s, %s, %s) 
                ON CONFLICT (key) DO NOTHING
            """, (key, val, desc))

        # 3. Force update the rental terms text if it is empty
        cur.execute("SELECT value FROM settings WHERE key = 'rental_terms'")
        existing_terms = cur.fetchone()
        if not existing_terms or not existing_terms['value']:
            terms_text = "Fuel Policy: Return the vehicle with the same fuel level as at pickup.\nMileage Rule: 250 km per day limit. Excess charged at ₱10/km.\nDriver Responsibility: You must be the primary driver with a valid verified license.\nLate Return: Penalty of ₱500 per hour for late returns.\nDamages: Any damages not covered by your selected insurance are your responsibility.\nCancellation: 20% reservation fee is non-refundable if cancelled less than 48 hours before pickup."
            cur.execute("UPDATE settings SET value = %s WHERE key = 'rental_terms'", (terms_text,))

        # 4. Insert configurable cancellation policy settings
        cur.execute("""
            INSERT INTO settings (key, value, description)
            VALUES 
                ('cancellation_deadline_hours', '48', 'Hours before pickup required for full refund eligibility'),
                ('cancellation_penalty_percent', '20', 'Non-refundable fee percentage if cancelled within deadline'),
                ('low_fuel_alert_threshold', '1/4', 'Fuel level threshold that triggers low fuel warnings (Full, 3/4, 1/2, 1/4, Reserve, Off)'),
                ('max_booking_duration_days', '730', 'Maximum rental duration in days. Bookings exceeding this limit will be rejected (default: 730 days = 2 years)')
            ON CONFLICT (key) DO NOTHING
        """)

        # 4b. Insert PayMongo gateway configuration settings
        cur.execute("""
            INSERT INTO settings (key, value, description)
            VALUES 
                ('paymongo_mode', 'test', 'PayMongo Environment Mode: test (Sandbox) or live (Production)'),
                ('paymongo_test_secret_key', '', 'PayMongo Test Secret Key (sk_test_...)'),
                ('paymongo_test_public_key', '', 'PayMongo Test Public Key (pk_test_...)'),
                ('paymongo_live_secret_key', '', 'PayMongo Live Secret Key (sk_live_...)'),
                ('paymongo_live_public_key', '', 'PayMongo Live Public Key (pk_live_...)'),
                ('paymongo_webhook_secret', '', 'PayMongo Webhook Signing Secret (whsec_...)')
            ON CONFLICT (key) DO NOTHING
        """)

        # 4c. Insert Verification policy settings (license, emergency contact, live selfie)
        cur.execute("""
            INSERT INTO settings (key, value, description)
            VALUES 
                ('require_license_verification', 'true', 'Require approved driver license before booking approval'),
                ('require_emergency_contact', 'true', 'Require emergency contact details before booking'),
                ('require_live_selfie', 'true', 'Require live selfie or profile picture before license upload and booking')
            ON CONFLICT (key) DO NOTHING
        """)


        # 5. Create vehicle_expenses table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS vehicle_expenses (
                id SERIAL PRIMARY KEY,
                vehicle_id INTEGER REFERENCES vehicles(id) ON DELETE CASCADE,
                expense_type VARCHAR(50) NOT NULL,
                amount DECIMAL(10, 2) NOT NULL,
                expense_date DATE NOT NULL,
                description TEXT,
                proof_image_url TEXT,
                recorded_by INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        commit_db()


    except Exception as e:
        pass


    finally:

        if 'cur' in locals(): cur.close()



# Run migration on startup
if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_settings_v2()
    except Exception as _e:
        pass



def migrate_payment_cancellation():

    """Adds columns for downpayments and customer cancellations."""

    try:

        cur = get_cursor()

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS payment_type VARCHAR(50) DEFAULT 'Full'")

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS amount_paid DECIMAL(10,2) DEFAULT 0")

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS balance_amount DECIMAL(10,2) DEFAULT 0")

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cancellation_reason TEXT")

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cancelled_by VARCHAR(50)")

        commit_db()


    except Exception as e:
        pass


    finally:

        if 'cur' in locals(): cur.close()



if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_payment_cancellation()
    except Exception as _e:
        pass


def migrate_notifications():

    """Creates the notifications table for in-app notifications."""

    try:

        cur = get_cursor()

        cur.execute("""

            CREATE TABLE IF NOT EXISTS notifications (

                id         BIGSERIAL PRIMARY KEY,

                user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,

                admin_id   INTEGER REFERENCES admins(id) ON DELETE CASCADE,

                title      TEXT NOT NULL,

                message    TEXT NOT NULL,

                type       TEXT NOT NULL,

                is_read    BOOLEAN NOT NULL DEFAULT FALSE,

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                CONSTRAINT chk_one_recipient CHECK (

                    (user_id IS NOT NULL AND admin_id IS NULL) OR

                    (user_id IS NULL AND admin_id IS NOT NULL)

                )

            )

        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user_id ON notifications (user_id, created_at DESC)")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_admin_id ON notifications (admin_id, created_at DESC)")

        commit_db()


    except Exception as e:
        pass


    finally:

        if 'cur' in locals(): cur.close()



if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_notifications()
    except Exception as _e:
        pass

def migrate_chat():

    """Creates or migrates the chat_messages table for in-app admin-customer chat.
    If the old chatbot table exists (with user_message/bot_response columns), drops and recreates it.
    """

    try:

        cur = get_cursor()

        # Check if the table exists with the OLD schema (chatbot columns)
        cur.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name='chat_messages' AND column_name='user_message'
        """)
        has_old_schema = cur.fetchone()

        if has_old_schema:
            # Old chatbot table - drop and recreate with new live-chat schema
            cur.execute("DROP TABLE IF EXISTS chat_messages CASCADE")
            commit_db()

        cur.execute("""

            CREATE TABLE IF NOT EXISTS chat_messages (

                id           BIGSERIAL PRIMARY KEY,

                sender_type  VARCHAR(10) NOT NULL CHECK (sender_type IN ('user','admin')),

                sender_id    INTEGER NOT NULL,

                receiver_type VARCHAR(10) NOT NULL CHECK (receiver_type IN ('user','admin')),

                receiver_id  INTEGER NOT NULL,

                message      TEXT NOT NULL,

                is_read      BOOLEAN NOT NULL DEFAULT FALSE,

                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()

            )

        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_user ON chat_messages (sender_id, receiver_id, created_at DESC)")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_receiver ON chat_messages (receiver_type, receiver_id, is_read)")

        commit_db()


    except Exception as e:
        pass


    finally:

        if 'cur' in locals(): cur.close()



if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_chat()
    except Exception as _e:
        pass

def migrate_fcm_tokens():
    """Adds fcm_token column to users and admins tables for push notifications."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS fcm_token TEXT")
        cur.execute("ALTER TABLE admins ADD COLUMN IF NOT EXISTS fcm_token TEXT")
        commit_db()
    except Exception as e:
        pass
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_fcm_tokens()
    except Exception as _e:
        pass


def migrate_violation_system():
    """Creates violation tracking columns and user_violation_history table for the Strike/Suspension system."""
    try:
        cur = get_cursor()

        # Add violation tracking columns to users table
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS violation_strikes INT DEFAULT 0")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS violation_last_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS booking_suspension_until TIMESTAMPTZ")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS violation_commitment_fee_required BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS violation_permanently_restricted BOOLEAN DEFAULT FALSE")

        # Add payment warning tracking columns to bookings table
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS warning_15min_sent BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS warning_5min_sent BOOLEAN DEFAULT FALSE")

        # Create violation history table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_violation_history (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL,
                booking_id INTEGER,
                violation_number INT NOT NULL,
                suspension_type VARCHAR(50),
                suspension_until TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                reset_by_admin_id INTEGER,
                reset_at TIMESTAMPTZ,
                reset_note TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_uvh_user_id ON user_violation_history (user_id, created_at DESC)")

        # Insert default violation system settings
        violation_settings = [
            ('violation_max_strikes', '3', 'Number of violations before permanent restriction'),
            ('violation_1st_suspension_hours', '24', 'Hours suspended after 1st violation'),
            ('violation_2nd_suspension_days', '7', 'Days suspended after 2nd violation'),
            ('violation_commitment_fee_amount', '200', 'Non-refundable commitment fee (PHP) required on next booking after violation'),
            ('violation_auto_reset_clean_days', '30', 'Days of no violations before auto-reset of strike count'),
            ('violation_warning_15min_enabled', 'true', 'Send 15-minute payment warning notification'),
            ('violation_warning_5min_enabled', 'true', 'Send 5-minute payment warning notification'),
        ]
        for key, val, desc in violation_settings:
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES (%s, %s, %s)
                ON CONFLICT (key) DO NOTHING
            """, (key, val, desc))

        commit_db()
        print("DEBUG: migrate_violation_system completed successfully.")
    except Exception as e:
        print(f"DEBUG: migrate_violation_system error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_violation_system()
    except Exception as _e:
        pass


def migrate_return_reminders():
    """Creates tracking table for 3d, 24h, 5h, 1h, 30m, and overdue return warnings."""
    try:
        import psycopg
        from config import SUPABASE_DB_URL
        conn = psycopg.connect(conninfo=SUPABASE_DB_URL)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_return_reminders (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
                milestone VARCHAR(20) NOT NULL,
                sent_at TIMESTAMPTZ DEFAULT NOW(),
                customer_notified BOOLEAN DEFAULT TRUE,
                admin_notified BOOLEAN DEFAULT TRUE,
                UNIQUE(booking_id, milestone)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_brr_booking_milestone ON booking_return_reminders (booking_id, milestone)")
        conn.commit()
        cur.close()
        conn.close()
        print("DEBUG: migrate_return_reminders completed successfully.")
    except Exception as e:
        print(f"DEBUG: migrate_return_reminders error (non-fatal): {e}")

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_return_reminders()
    except Exception as _e:
        pass


def migrate_penalty_settings():
    """Seeds default settings for Penalty & Late Return Management."""
    try:
        cur = get_cursor()
        penalty_defaults = [
            ('late_return_auto_apply_enabled', 'false', 'Auto-apply penalty when return deadline passes'),
            ('late_return_grace_period_mins', '15', 'Minutes of grace period before late penalty starts'),
            ('late_return_hourly_rate', '300', 'Hourly rate charged for late return (PHP)'),
            ('late_return_fixed_base_fee', '200', 'Base fee charged upon late return (PHP)'),
            ('late_return_max_penalty_cap', '5000', 'Maximum cap on late return penalties (PHP)'),
            ('block_booking_on_unpaid_penalty', 'true', 'Block new bookings if customer has unpaid balance/penalty'),
            ('cleaning_fee_standard', '500', 'Standard dirty vehicle cleaning fee (PHP)'),
            ('refuel_price_per_liter', '65', 'Fuel fee per missing liter (PHP)'),
        ]
        for k, v, d in penalty_defaults:
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES (%s, %s, %s)
                ON CONFLICT (key) DO NOTHING
            """, (k, v, d))
        commit_db()
        print("DEBUG: migrate_penalty_settings completed successfully.")
    except Exception as e:
        print(f"DEBUG: migrate_penalty_settings error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_penalty_settings()
    except Exception as _e:
        pass



def migrate_extensions_v1():
    """Creates booking_extensions and booking_conflicts tables and adds extension columns to bookings."""
    try:
        cur = get_cursor()
        # 1. Ensure booking_extensions table exists
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_extensions (
                id                BIGSERIAL PRIMARY KEY,
                booking_id        INTEGER NOT NULL,
                requested_by      INTEGER NOT NULL,
                original_end_date DATE NOT NULL,
                new_end_date      DATE NOT NULL,
                extension_days    INTEGER NOT NULL,
                extension_price   NUMERIC(12,2) NOT NULL,
                payment_method    VARCHAR(100),
                reference_number  VARCHAR(200),
                payment_proof_url TEXT,
                status            VARCHAR(20) DEFAULT 'pending',
                admin_note        TEXT,
                created_at        TIMESTAMPTZ DEFAULT NOW(),
                updated_at        TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        cur.execute("ALTER TABLE booking_extensions ADD COLUMN IF NOT EXISTS approved_by_admin_id INTEGER")
        cur.execute("ALTER TABLE booking_extensions ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE booking_extensions ADD COLUMN IF NOT EXISTS has_conflicts BOOLEAN DEFAULT FALSE")

        # 2. Add extension columns to bookings table
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS has_active_extension BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS extension_count INT DEFAULT 0")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS is_conflict_affected BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS conflict_id INT DEFAULT NULL")

        # 3. Create booking_conflicts table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_conflicts (
                id                              BIGSERIAL PRIMARY KEY,
                extension_id                    INTEGER NOT NULL,
                affected_booking_id             INTEGER NOT NULL,
                affected_user_id                INTEGER NOT NULL,
                conflict_start_date             DATE,
                conflict_end_date               DATE,
                resolution_status               VARCHAR(50) DEFAULT 'Pending',
                resolution_deadline             TIMESTAMPTZ,
                selected_alternative_vehicle_id INTEGER,
                refund_amount                   NUMERIC(12,2),
                refund_status                   VARCHAR(50) DEFAULT 'Pending',
                refund_transaction_id           VARCHAR(200),
                customer_notified_at            TIMESTAMPTZ,
                customer_responded_at           TIMESTAMPTZ,
                created_at                      TIMESTAMPTZ DEFAULT NOW(),
                updated_at                      TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        commit_db()
        print("DEBUG: migrate_extensions_v1 completed successfully.")
    except Exception as e:
        print(f"DEBUG: migrate_extensions_v1 error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_extensions_v1()
    except Exception as _e:
        pass


def migrate_license_details_table():
    """Creates the normalized license_details table (user_id as PK) if it doesn't exist."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS license_details (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                full_name VARCHAR(255),
                date_of_birth DATE,
                license_number VARCHAR(100),
                expiry_date DATE,
                issuing_country_state VARCHAR(100),
                license_class VARCHAR(50),
                emergency_contact_name VARCHAR(255),
                emergency_contact_phone VARCHAR(50),
                emergency_contact_relationship VARCHAR(100),
                license_front_url TEXT,
                license_back_url TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE license_details ADD COLUMN IF NOT EXISTS id SERIAL;")
        cur.execute("ALTER TABLE license_details ADD COLUMN IF NOT EXISTS license_class VARCHAR(50);")
        cur.execute("ALTER TABLE license_details ADD COLUMN IF NOT EXISTS address TEXT;")
        commit_db()
    except Exception as e:
        pass
    finally:
        if 'cur' in locals() and cur: cur.close()


if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_license_details_table()
    except Exception as _e:
        pass


def migrate_refund_columns():
    """Ensures refund tracking columns exist on bookings table."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_amount NUMERIC(12,2)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_method VARCHAR(100)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_ref VARCHAR(200)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_note TEXT")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_proof_url TEXT")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_channel VARCHAR(50)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_account_name VARCHAR(200)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_account_number VARCHAR(100)")
        commit_db()
    except Exception as e:
        pass
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_refund_columns()
    except Exception as _e:
        pass


def migrate_loyalty_points():
    """Ensures loyalty_points column exists on users table."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS loyalty_points INTEGER DEFAULT 0")
        commit_db()
    except Exception as e:
        pass
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_loyalty_points()
    except Exception as _e:
        pass


def migrate_google_auth_columns():
    """Ensures all columns required by the google_auth route exist in the users table.
    This replaces the disabled migrate_settings_v2() which had these columns commented out."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS google_id TEXT")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_provider VARCHAR(50) DEFAULT 'email'")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS force_logout_at TIMESTAMPTZ DEFAULT NULL")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_email_verified BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_driver INT DEFAULT 0")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified INT DEFAULT 0")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_frozen BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS freeze_reason TEXT")
        commit_db()
        print("[MIGRATION] google_auth_columns migration completed successfully")
    except Exception as e:
        print(f"[MIGRATION] google_auth_columns migration error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()


def migrate_no_show_column():
    """Ensures no_show_notified_at column exists in the bookings table for no show email/push alerts tracking."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS no_show_notified_at TIMESTAMPTZ")
        commit_db()
        print("[MIGRATION] migrate_no_show_column completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_no_show_column error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()


def migrate_booking_reviews():
    """Ensures booking_id column exists in reviews table and completed_at in bookings table."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS booking_id INTEGER")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP")
        commit_db()
        print("[MIGRATION] migrate_booking_reviews completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_booking_reviews error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()


def migrate_smtp_oauth_keys():
    """Ensures Google SMTP OAuth settings keys exist in the settings table."""
    try:
        cur = get_cursor()
        new_configs = [
            ('smtp_oauth_email', '', 'Gmail account connected via OAuth for notifications'),
            ('smtp_oauth_refresh_token', '', 'Google OAuth Refresh Token for SMTP access'),
            ('smtp_oauth_access_token', '', 'Google OAuth Access Token for SMTP access'),
            ('smtp_oauth_token_expiry', '', 'Expiry timestamp of SMTP access token'),
        ]
        for key, val, desc in new_configs:
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES (%s, %s, %s)
                ON CONFLICT (key) DO NOTHING
            """, (key, val, desc))
        commit_db()
        print("[MIGRATION] migrate_smtp_oauth_keys completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_smtp_oauth_keys error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()


def migrate_archive_columns():
    """Ensures archive columns, created_at, and indexes exist in bookings, activity_logs, and notifications."""
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS is_archived BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP WITH TIME ZONE DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS archived_by VARCHAR(100) DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS archive_reason VARCHAR(255) DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS merged_into_id INTEGER DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS pre_merge_snapshot JSONB DEFAULT NULL")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_platform VARCHAR(100) DEFAULT ''")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_account VARCHAR(255) DEFAULT ''")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT ''")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_platform VARCHAR(100) DEFAULT ''")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_account VARCHAR(255) DEFAULT ''")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT ''")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bookings_is_archived ON bookings (is_archived, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bookings_merged_into ON bookings (merged_into_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_created_at ON activity_logs (created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_cleanup ON notifications (is_read, created_at)")
        commit_db()
        print("[MIGRATION] migrate_archive_columns completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_archive_columns error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_chat_faq_and_ai_controls():
    """Ensures settings and chat_faqs tables exist and seeds default Live Chat FAQs and AI Assistant settings."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key VARCHAR(100) PRIMARY KEY,
                value TEXT,
                description TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_faqs (
                id SERIAL PRIMARY KEY,
                category VARCHAR(50) DEFAULT 'general',
                chip_label VARCHAR(100) NOT NULL,
                question TEXT NOT NULL,
                keywords TEXT NOT NULL,
                answer TEXT NOT NULL,
                display_order INT DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        default_settings = [
            ("chat_faq_enabled", "true", "Show FAQ quick chips in customer live chat"),
            ("chat_faq_autoreply_enabled", "true", "Enable automated FAQ replies in live chat"),
            ("ai_assistant_enabled", "true", "Show floating AI assistant widget on customer web and mobile"),
            ("ai_assistant_autoreply_enabled", "true", "Enable AI assistant smart auto-responses"),
            ("ai_assistant_greeting", "Hello! 👋 I'm the Autoride assistant. Ask me about booking, pricing, requirements, payments, and more!", "Welcome message when opening AI assistant"),
            ("ai_assistant_fallback", "I'm sorry, I didn't quite understand that. Please leave your message and our support team will get back to you!", "Fallback response when AI cannot answer")
        ]
        for k, v, d in default_settings:
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES (%s, %s, %s)
                ON CONFLICT (key) DO NOTHING;
            """, (k, v, d))

        cur.execute("SELECT COUNT(*) AS total FROM chat_faqs")
        row = cur.fetchone()
        count = row['total'] if row else 0
        if count == 0:
            default_faqs = [
                (
                    "payment",
                    "💳 20% DP & Balance",
                    "How does the 20% downpayment and balance payment upon pickup work?",
                    "20%, downpayment, down payment, dp, balance, upon pickup, delivery payment, full payment, how does the 20%",
                    "📌 **Downpayment & Balance Payment Policy:**\n\n• **20% Downpayment:** A minimum 20% downpayment (reservation deposit) is required to secure and confirm your booking.\n• **Full Balance Payment:** The remaining 80% balance must be settled in full upon physical vehicle pickup or delivery before vehicle keys are handed over.\n• **Accepted Payment Methods:** Online via PayMongo (GCash, Maya, Debit/Credit Card) or Cash upon release.",
                    1
                ),
                (
                    "requirements",
                    "🪪 IDs & License",
                    "What are the valid IDs and license requirements to rent?",
                    "requirement, requirements, license, valid id, documents, kailangan, what are the valid ids",
                    "📌 **Rental Requirements & Eligibility:**\n\n• **Age:** Primary renter must be at least 21 years old.\n• **Driver's License:** Original, valid government-issued Driver's License.\n• **Secondary ID:** At least 1 valid government ID (Passport, UMID, National ID, PhilSys, SSS, etc.).\n• **Account Verification:** Profile with driver's license photos must be approved in the app.",
                    2
                ),
                (
                    "fuel",
                    "⛽ Fuel & Mileage",
                    "What is the fuel and mileage policy?",
                    "fuel, gas, mileage, gasolina, petrol, diesel, km/day, fuel and mileage policy",
                    "📌 **Fuel & Mileage Policy:**\n\n• **Fuel (Same-to-Same):** Return the vehicle with the exact same fuel level as recorded during pickup inspection. Refueling charges + ₱200 fee apply if returned lower.\n• **Mileage Limit:** Standard limit is 250 km/day (unless unlimited mileage package was selected). Excess mileage is charged at ₱10/km.",
                    3
                ),
                (
                    "extensions",
                    "📅 Extend Rental",
                    "How can I extend my current active rental?",
                    "extend, extension, pahaba, dagdag araw, mag extend, how can i extend",
                    "📌 **Rental Extension Policy:**\n\n• Extensions must be requested through the app under **My Bookings** at least 4 hours before your scheduled drop-off time.\n• Extensions are subject to vehicle availability and approval.\n• Unauthorized late returns incur a late fee of ₱500 per hour.",
                    4
                ),
                (
                    "cancellation",
                    "❌ Cancellation",
                    "What is the cancellation and refund policy?",
                    "cancel, cancellation, refund, i-cancel, kansela, cancellation and refund policy",
                    "📌 **Cancellation & Refund Policy:**\n\n• **48+ hours before pickup:** Full refund or booking credit of your 20% downpayment.\n• **24 to 48 hours before pickup:** 50% reservation cancellation fee applies.\n• **Less than 24 hours / No-show:** 20% downpayment is non-refundable.",
                    5
                )
            ]
            for cat, chip, q, kw, ans, ord_num in default_faqs:
                cur.execute("""
                    INSERT INTO chat_faqs (category, chip_label, question, keywords, answer, display_order, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s, TRUE)
                """, (cat, chip, q, kw, ans, ord_num))
        commit_db()
        print("[MIGRATION] migrate_chat_faq_and_ai_controls completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_chat_faq_and_ai_controls error (non-fatal): {e}")
    finally:
        if 'cur' in locals(): cur.close()

# ==================== DYNAMIC STAFF PERMISSIONS & REQUESTS ====================

ALL_DELEGATABLE_PERMISSIONS = {
    'perm_chat_ai': {
        'key': 'perm_chat_ai',
        'label': 'Live Chat FAQ & AI Assistant Controls',
        'desc': 'Manage FAQ quick buttons, toggle AI chatbot, auto-replies'
    },
    'perm_blackout_dates': {
        'key': 'perm_blackout_dates',
        'label': 'Blackout Dates Management',
        'desc': 'Block or unblock dates on the booking calendar'
    },
    'perm_addons': {
        'key': 'perm_addons',
        'label': 'Add-ons & Pricing Management',
        'desc': 'Create, edit, and price rental add-ons (helmets, seats, etc.)'
    },
    'perm_locations': {
        'key': 'perm_locations',
        'label': 'Locations & Delivery Zones',
        'desc': 'Manage pickup/dropoff branches, zones, and delivery fees'
    },
    'perm_system_config': {
        'key': 'perm_system_config',
        'label': 'System Rules Configuration',
        'desc': 'Configure min/max rental days, buffer hours, business contact'
    },
    'perm_reports_view': {
        'key': 'perm_reports_view',
        'label': 'Analytics & Reports View',
        'desc': 'View operational statistics and reports tab'
    }
}

def migrate_vehicle_gps_logs():
    """Ensures vehicle_gps_logs table exists and vehicles table has last_address and gps_status."""
    try:
        cur = get_cursor()
        cur.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'vehicles' AND column_name = 'last_address') THEN
                    ALTER TABLE vehicles ADD COLUMN last_address TEXT;
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'vehicles' AND column_name = 'gps_status') THEN
                    ALTER TABLE vehicles ADD COLUMN gps_status VARCHAR(30) DEFAULT 'offline';
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'vehicles' AND column_name = 'gps_device_token') THEN
                    ALTER TABLE vehicles ADD COLUMN gps_device_token TEXT;
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'vehicles' AND column_name = 'gps_device_name') THEN
                    ALTER TABLE vehicles ADD COLUMN gps_device_name VARCHAR(100);
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'vehicles' AND column_name = 'gps_server') THEN
                    ALTER TABLE vehicles ADD COLUMN gps_server VARCHAR(100) DEFAULT 'sgp1.blynk.cloud';
                END IF;
            END $$;
        """)
        cur.execute("""
            UPDATE vehicles
            SET gps_device_token = '6fub_AeSZfywBab9j-d7KRXWKFPMwIxz',
                gps_device_name = 'Tracker Unit 1',
                gps_server = 'sgp1.blynk.cloud'
            WHERE id = 12 AND (gps_device_token IS NULL OR gps_device_token = '');
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS vehicle_gps_logs (
                id SERIAL PRIMARY KEY,
                vehicle_id INT NOT NULL,
                latitude DOUBLE PRECISION NOT NULL,
                longitude DOUBLE PRECISION NOT NULL,
                speed NUMERIC DEFAULT 0,
                address TEXT,
                gps_status VARCHAR(30) DEFAULT 'online',
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_vehicle_gps_logs_veh_id ON vehicle_gps_logs(vehicle_id, created_at DESC);
        """)
        commit_db()
        print("[MIGRATION] migrate_vehicle_gps_logs completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_vehicle_gps_logs error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_staff_permissions_and_requests():
    """Ensures staff_permissions and permission_requests tables exist."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS staff_permissions (
                id SERIAL PRIMARY KEY,
                staff_id INT NOT NULL,
                permission_key VARCHAR(100) NOT NULL,
                is_granted BOOLEAN DEFAULT TRUE,
                granted_by INT,
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE(staff_id, permission_key)
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS permission_requests (
                id SERIAL PRIMARY KEY,
                staff_id INT NOT NULL,
                staff_name VARCHAR(150),
                staff_email VARCHAR(150),
                permission_key VARCHAR(100) NOT NULL,
                permission_label VARCHAR(150) NOT NULL,
                reason TEXT,
                status VARCHAR(30) DEFAULT 'pending',
                reviewed_by INT,
                reviewed_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        commit_db()
        print("[MIGRATION] migrate_staff_permissions_and_requests completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_staff_permissions_and_requests error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_insurance_options():
    """Ensures insurance_options table exists and has default coverage tiers."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS insurance_options (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                price_per_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
                description TEXT,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("SELECT COUNT(*) as cnt FROM insurance_options")
        row = cur.fetchone()
        if not row or int(row['cnt']) == 0:
            cur.execute("""
                INSERT INTO insurance_options (name, price_per_day, description, is_active)
                VALUES
                    ('Basic Protection', 0.00, 'Standard passenger and third-party liability.', TRUE),
                    ('Standard Protection', 500.00, 'Collision Damage Waiver (CDW) with ₱10k deductible.', TRUE),
                    ('Premium Protection', 1200.00, 'Full coverage, zero deductible, and roadside assistance.', TRUE)
            """)
        commit_db()
        print("[MIGRATION] migrate_insurance_options completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_insurance_options error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_driver_wage_policy():
    """Ensure driver wage and overtime columns exist in bookings table and seed settings."""
    try:
        cur = get_cursor()
        cur.execute("""
            ALTER TABLE bookings
            ADD COLUMN IF NOT EXISTS driver_fee NUMERIC(10,2) DEFAULT 0.00,
            ADD COLUMN IF NOT EXISTS driver_ot_hours NUMERIC(10,2) DEFAULT 0.00,
            ADD COLUMN IF NOT EXISTS driver_ot_rate NUMERIC(10,2) DEFAULT 95.00,
            ADD COLUMN IF NOT EXISTS driver_ot_amount NUMERIC(10,2) DEFAULT 0.00,
            ADD COLUMN IF NOT EXISTS driver_ot_collection_method VARCHAR(50) DEFAULT 'direct_cash',
            ADD COLUMN IF NOT EXISTS driver_ot_notes TEXT;
        """)
        cur.execute("""
            INSERT INTO settings (key, value, description)
            VALUES 
                ('driver_service_enabled', 'true', 'Enable Chauffeur / With Driver Service option for customers'),
                ('driver_daily_wage', '755', 'Standard Daily Driver Wage in PHP (per day)'),
                ('driver_shift_hours', '8', 'Standard Driver Shift Duty Hours per day'),
                ('driver_overtime_rate', '95', 'Driver Overtime (OT) Hourly Rate in PHP (per hour)'),
                ('driver_meals_lodging_policy', 'Renter shoulders driver meals & lodging for out-of-town/overnight trips', 'Driver Meals & Lodging Policy Notice displayed during booking')
            ON CONFLICT (key) DO NOTHING;
        """)
        commit_db()
        print("[MIGRATION] migrate_driver_wage_policy completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_driver_wage_policy error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_calendar_color():
    """Ensure calendar_color column exists in bookings table."""
    try:
        cur = get_cursor()
        cur.execute("""
            ALTER TABLE bookings
            ADD COLUMN IF NOT EXISTS calendar_color VARCHAR(30);
        """)
        commit_db()
        print("[MIGRATION] migrate_calendar_color completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_calendar_color error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_masked_users_view():
    """Ensures masked_users view exists in database for privacy-safe inspection."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE OR REPLACE VIEW masked_users AS
            SELECT 
                id,
                full_name,
                CASE 
                    WHEN email IS NULL OR email = '' THEN email
                    WHEN LENGTH(SPLIT_PART(email, '@', 1)) <= 3 THEN CONCAT(LEFT(SPLIT_PART(email, '@', 1), 1), '***@', SPLIT_PART(email, '@', 2))
                    ELSE CONCAT(LEFT(SPLIT_PART(email, '@', 1), 2), '*********', RIGHT(SPLIT_PART(email, '@', 1), 2), '@', SPLIT_PART(email, '@', 2))
                END AS email,
                phone,
                role,
                is_verified,
                is_email_verified,
                is_frozen,
                is_regular_customer,
                loyalty_points,
                created_at
            FROM users;
        """)
        commit_db()
        print("[MIGRATION] migrate_masked_users_view completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_masked_users_view error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_email_verification_otps():
    """Ensures email_verification_otps table exists in public schema."""
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_verification_otps (
                email VARCHAR(255) PRIMARY KEY,
                otp VARCHAR(10) NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            );
        """)
        commit_db()
        print("[MIGRATION] migrate_email_verification_otps completed successfully")
    except Exception as e:
        print(f"[MIGRATION] migrate_email_verification_otps error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

def migrate_primary_superadmin():
    """Migrates the first superadmin (superadmin@autoride.com) to admin@arcph.net with password Abcd1234."""
    try:
        import bcrypt
        cur = get_cursor()
        hashed_pw = bcrypt.hashpw('Abcd1234'.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        cur.execute("SELECT id, email, role FROM users WHERE LOWER(email) = 'superadmin@autoride.com'")
        old_sa = cur.fetchone()
        if old_sa:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = 'admin@arcph.net'")
            existing_target = cur.fetchone()
            if existing_target and existing_target['id'] != old_sa['id']:
                cur.execute("UPDATE users SET password = %s, role = 'super_admin', is_verified = 2 WHERE id = %s", (hashed_pw, existing_target['id']))
                cur.execute("DELETE FROM users WHERE id = %s", (old_sa['id'],))
            else:
                cur.execute("UPDATE users SET email = 'admin@arcph.net', password = %s, role = 'super_admin', is_verified = 2 WHERE id = %s", (hashed_pw, old_sa['id']))
            commit_db()
            print("[MIGRATION] Successfully updated superadmin to admin@arcph.net with password Abcd1234")
        else:
            cur.execute("SELECT id FROM users WHERE LOWER(email) = 'admin@arcph.net'")
            existing = cur.fetchone()
            if existing:
                cur.execute("UPDATE users SET password = %s, role = 'super_admin', is_verified = 2 WHERE id = %s", (hashed_pw, existing['id']))
                commit_db()
                print("[MIGRATION] Updated password for admin@arcph.net to Abcd1234")
            else:
                cur.execute("""
                    INSERT INTO users (full_name, email, password, role, is_verified, phone_number)
                    VALUES ('Super Admin', 'admin@arcph.net', %s, 'super_admin', 2, '09000000000')
                """, (hashed_pw,))
                commit_db()
                print("[MIGRATION] Created superadmin admin@arcph.net")
    except Exception as e:
        print(f"[MIGRATION] migrate_primary_superadmin error: {e}")
    finally:
        if 'cur' in locals(): cur.close()

if not os.environ.get('VERCEL') or os.environ.get('RUN_MIGRATIONS') == '1':
    try:
        with app.app_context():
            migrate_google_auth_columns()
            migrate_no_show_column()
            migrate_booking_reviews()
            migrate_smtp_oauth_keys()
            migrate_archive_columns()
            migrate_chat_faq_and_ai_controls()
            migrate_staff_permissions_and_requests()
            migrate_vehicle_gps_logs()
            migrate_insurance_options()
            migrate_driver_wage_policy()
            migrate_calendar_color()
            migrate_masked_users_view()
            migrate_email_verification_otps()
            migrate_primary_superadmin()
    except Exception as _e:
        print(f"[STARTUP ERROR] {_e}")




@app.before_request

def log_request_info():
    pass





def log_activity(admin_id, admin_name, action, target_type=None, target_id=None, details=None):

    ip = request.remote_addr

    try:

        cur = get_cursor()

        cur.execute("""

            INSERT INTO activity_logs (admin_id, admin_name, action, target_type, target_id, details, ip_address)

            VALUES (%s, %s, %s, %s, %s, %s, %s)

        """, (admin_id, admin_name, action, target_type, target_id, details, ip))

        commit_db()

    except Exception as e:

        print(f"FAILED TO LOG ACTIVITY: {e}")
        try:
            get_db().rollback()
        except:
            pass

    finally:

        if 'cur' in locals(): cur.close()



from flask import send_from_directory, render_template



@app.route('/admin_app/<path:filename>')
@app.route('/api/admin_app/<path:filename>')
def serve_admin_app(filename):

    return send_from_directory('../admin_app', filename)



@app.route('/admin_mobile/<path:filename>')
@app.route('/api/admin_mobile/<path:filename>')
def serve_admin_mobile(filename):

    return send_from_directory('../admin_mobile/www', filename)



@app.route('/privacy-policy')
@app.route('/api/privacy-policy')
def privacy_policy():

    """Serve the Privacy Policy page for Google Play Console compliance"""

    return render_template('privacy_policy.html')



UPLOAD_FOLDER = '/tmp/uploads'
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER



@app.route('/uploads/<path:filename>')
@app.route('/api/uploads/<path:filename>')
def serve_uploads(filename):
    if '..' in filename or filename.startswith(('/', '\\')):
        return jsonify({"error": "Invalid file path"}), 400
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)



app.config['DEBUG'] = DEBUG



# Note: We now use db_pool from database.py instead of mysql.init_app



# Since we are using a connection pool, we need to manage connections per request

# To make this seamless with the existing code, we will store the connection in Flask's g object



# Database helpers are now in database.py

from database import get_db, get_cursor, commit_db



DISPOSABLE_EMAIL_DOMAINS = {
    'mailinator.com', 'yopmail.com', 'guerrillamail.com', 'guerrillamail.net', 'guerrillamail.org',
    'guerrillamail.biz', 'guerrillamailblock.com', 'sharklasers.com', 'grr.la', 'pokemail.net', 'spam4.me',
    'temp-mail.org', 'temp-mail.io', 'tempmail.com', 'tempmail.net', 'tempmailo.com', 'mytempmail.com',
    'mytempmail.net', 'tempreceive.com', 'tempail.com', 'tempinbox.com', 'tempinbox.co.uk', 'tempmail24.net',
    '10minutemail.com', '10minutemail.net', '10minutemail.org', 'minutemail.com', 'minuteinbox.com',
    'throwawaymail.com', 'throwaway.email', 'trashmail.com', 'trashmail.net', 'trashmail.me', 'trashmail.org',
    'trashmail.at', 'trashmail.de', 'trash-mail.com', 'dispostable.com', 'disposablemail.com', 'disposable.email',
    'getairmail.com', 'mohmal.com', 'mohmal.in', 'fakemailgenerator.com', 'generator.email', 'mytemp.email',
    'nada.ltd', 'getnada.com', 'inboxkitten.com', 'crazymailing.com', 'crazymail.com', 'dropmail.me',
    'emailondeck.com', 'burnermail.io', 'tmpmail.org', 'tmpmail.net', 'internalmail.net', 'maildrop.cc',
    'harakirimail.com', 'boun.cr', 'byom.de', 'mailcatch.com', 'fakeinbox.com', 'trashinbox.com',
    'mailnesia.com', 'luxusmail.org', 'spamgourmet.com', 'incognitomail.com', 'anonymbox.com',
    'armyspy.com', 'cuvox.de', 'dayrep.com', 'fleckens.hu', 'gustr.com', 'jourrapide.com',
    'rhyta.com', 'superrito.com', 'teleworm.us', 'tinypm.com', 'fakemail.net', 'filzmail.com',
    'hidemail.de', 'jetable.org', 'kasmail.com', 'meltmail.com', 'no-spam.ws', 'noclickemail.com',
    'nomail.xl.cx', 'nospam.ze.tc', 'safersignup.de', 'shortmail.net', 'spambox.us', 'spamfree24.org',
    'wegwerfadresse.de', 'wegwerfemail.de', 'whyspam.me', 'yapped.net', 'zippymail.info', 'zoemail.org',
    'tmail.ws', 'tempmailaddress.com', 'instant-mail.de', 'disposableaddress.com', 'burneremail.com',
    'getnada.edu', 'inboxproxy.com', 'tempmailer.com', 'throwawayemail.com', 'fake-box.com', 'trashbox.eu'
}

DISPOSABLE_EMAIL_KEYWORDS = (
    'tempmail', 'temp-mail', 'disposable', 'throwaway', '10minutemail', 'fakemail',
    'trashmail', 'mailinator', 'yopmail', 'guerrillamail', 'burnermail', 'dropmail',
    'getnada', 'fakeinbox'
)

def is_disposable_email(email: str) -> bool:
    """Returns True if the email belongs to a temporary or disposable email service."""
    if not email or '@' not in email:
        return False
    parts = email.strip().lower().split('@')
    if len(parts) != 2:
        return False
    domain = parts[1]
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        return True
    for kw in DISPOSABLE_EMAIL_KEYWORDS:
        if kw in domain:
            return True
    return False

RECOGNIZED_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "ymail.com", "rocketmail.com", "aol.com", "icloud.com", "me.com", "mac.com",
    "proton.me", "protonmail.com", "pm.me", "tuta.com", "tutanota.com", "gmx.com", "gmx.net",
    "zoho.com", "zohomail.com", "mail.com", "yandex.com", "yandex.ru", "fastmail.com", "hushmail.com",
    "yahoo.com.ph", "qq.com", "163.com", "126.com", "sina.com", "naver.com", "daum.net", "hanmail.net",
    "mail.ru", "list.ru", "bk.ru", "inbox.ru", "web.de", "t-online.de", "orange.fr", "free.fr",
    "comcast.net", "verizon.net", "att.net", "btinternet.com"
}

SOCIAL_NON_MAILBOX_DOMAINS = {
    "facebook.com", "fb.com", "meta.com", "youtube.com", "youtu.be", "tiktok.com",
    "instagram.com", "twitter.com", "x.com", "snapchat.com", "pinterest.com",
    "linkedin.com", "reddit.com", "twitch.tv", "discord.com", "discord.gg",
    "telegram.org", "t.me", "whatsapp.com", "messenger.com", "netflix.com", "spotify.com"
}

ALLOWED_INSTITUTIONAL_SUFFIXES = (
    ".edu.ph", ".edu", ".ac.uk", ".ac.jp", ".ac.kr", ".ac.nz", ".ac.za",
    ".edu.au", ".edu.sg", ".edu.my", ".edu.in", ".edu.hk", ".edu.tw",
    ".gov.ph", ".gov", ".gov.uk", ".gov.au", ".gov.sg", ".gov.my", ".go.jp", ".go.kr",
    ".org.ph", ".org", ".ngo",
    ".mil.ph", ".mil"
)

def validate_registration_email(email: str):
    """
    Validates that an email is legitimate, from a recognized email provider or institutional domain,
    and not a social media or disposable domain.
    Returns (is_valid: bool, error_message: str or None)
    """
    if not email or len(str(email).strip()) < 5 or len(str(email).strip()) > 60:
        return False, "Please enter a valid email address (between 5 and 60 characters)."
    
    clean = str(email).strip().lower()
    if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', clean):
        return False, "Please enter a valid email address format."
    
    parts = clean.split('@')
    if len(parts) != 2:
        return False, "Please enter a valid email address."
    domain = parts[1]
    
    if is_disposable_email(clean):
        return False, "Temporary or disposable email addresses are not supported. Please use a valid permanent email provider (e.g. Gmail, Outlook, Yahoo, iCloud)."
        
    for s_domain in SOCIAL_NON_MAILBOX_DOMAINS:
        if domain == s_domain or domain.endswith('.' + s_domain):
            return False, f"Social media websites ({domain}) cannot be used as email addresses. Please enter your actual email address (e.g. @gmail.com, @yahoo.com)."
            
    if domain in RECOGNIZED_EMAIL_DOMAINS:
        return True, None
        
    for suffix in ALLOWED_INSTITUTIONAL_SUFFIXES:
        if domain.endswith(suffix):
            return True, None
            
    return False, "Unrecognized email provider. Please use a recognized email provider (e.g. Gmail, Yahoo, Outlook, iCloud) or a valid school/institutional email."

def is_valid_email(email: str) -> bool:
    """Validates email format and max length of 60 chars."""
    if not email or len(email) > 60:
        return False
    email_regex = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(email_regex, email.strip()))

def validate_password_complexity(password: str):
    """
    Validates password complexity:
    - Min 8 chars, Max 64 chars
    - At least one uppercase letter
    - At least one lowercase letter
    - At least one digit
    - At least one special character
    """
    if not password:
        return False, "Password is required."
    if len(password) < 8 or len(password) > 64:
        return False, "Password must be between 8 and 64 characters."
    if not re.search(r'[A-Z]', password):
        return False, "Password must contain at least one uppercase letter."
    if not re.search(r'[a-z]', password):
        return False, "Password must contain at least one lowercase letter."
    if not re.search(r'\d', password):
        return False, "Password must contain at least one number."
    if not re.search(r'[^A-Za-z0-9]', password):
        return False, "Password must contain at least one special character."
    return True, None

def is_gmail(email: str) -> bool:
    """Check if the email domain is precisely @gmail.com"""
    return bool(email and email.lower().endswith('@gmail.com'))

def send_email_notifications(to_email, subject, body, is_html=False, trace_callback=None):
    """
    Sends email notifications. Uses the linked Google OAuth Gmail API if configured,
    otherwise falls back to standard SMTP configuration from database settings or environment variables.
    """
    def _trace(m):
        if trace_callback: trace_callback(m)
        print(m)

    _trace(f"[EMAIL_ENTRY] to={to_email}, subject={subject}")

    import requests

    try:
        cur = get_cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_refresh_token'")
        rt_row = cur.fetchone()
        refresh_token = rt_row['value'] if rt_row else None
        
        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_email'")
        email_row = cur.fetchone()
        sender_email = email_row['value'] if email_row else None
        
        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_access_token'")
        at_row = cur.fetchone()
        cached_access_token = at_row['value'] if at_row else None

        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_token_expiry'")
        exp_row = cur.fetchone()
        try:
            token_expiry = int(exp_row['value']) if exp_row and exp_row['value'] else 0
        except Exception:
            token_expiry = 0
            
        import time
        now = int(time.time())
        access_token = None

        if refresh_token and sender_email:
            # 1. Check if cached token is still valid (with 60-second safety margin)
            _trace(f"[OAUTH_EMAIL] cached_token={bool(cached_access_token)}, expiry={token_expiry}, now={now}")
            if cached_access_token and token_expiry > (now + 60):
                access_token = cached_access_token
                _trace("[OAUTH_EMAIL] Using cached access token")
            else:
                # Refresh access token using Google OAuth API
                import requests
                secret = os.environ.get('GOOGLE_CLIENT_SECRET', GOOGLE_CLIENT_SECRET or '')
                if secret:
                    token_url = "https://oauth2.googleapis.com/token"
                    refresh_data = {
                        'client_id': GOOGLE_CLIENT_ID,
                        'client_secret': secret,
                        'refresh_token': refresh_token,
                        'grant_type': 'refresh_token'
                    }
                    try:
                        res = requests.post(token_url, data=refresh_data, timeout=10)
                        if res.status_code == 200:
                            tokens = res.json()
                            access_token = tokens.get('access_token')
                            expires_in = tokens.get('expires_in', 3600)
                            expiry_ts = now + int(expires_in)
                            cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_access_token'", (access_token,))
                            cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_token_expiry'", (str(expiry_ts),))
                            commit_db()
                            _trace(f"[OAUTH_EMAIL] Refreshed access token successfully, expires_in={expires_in}")
                        else:
                            _trace(f"[OAUTH_EMAIL] Token refresh failed ({res.status_code}): {res.text}")
                    except Exception as ref_err:
                        _trace(f"[OAUTH_EMAIL] Token refresh error: {ref_err}")
                else:
                    _trace("[OAUTH_EMAIL] No GOOGLE_CLIENT_SECRET available for token refresh")

            _trace(f"[OAUTH_EMAIL] Final access_token available: {bool(access_token)}")
            if access_token:
                import base64
                from email.mime.text import MIMEText
                from email.mime.multipart import MIMEMultipart
                try:
                    if is_html:
                        msg = MIMEMultipart('alternative')
                        msg['Subject'] = subject
                        msg['From'] = f"Autoride System <{sender_email}>"
                        msg['To'] = to_email
                        msg.attach(MIMEText(body, 'html', 'utf-8'))
                    else:
                        msg = MIMEText(body)
                        msg['Subject'] = subject
                        msg['From'] = f"Autoride System <{sender_email}>"
                        msg['To'] = to_email
                        
                    raw_msg = base64.urlsafe_b64encode(msg.as_bytes()).decode('utf-8')
                    api_url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
                    headers = {
                        'Authorization': f"Bearer {access_token}",
                        'Content-Type': 'application/json'
                    }
                    send_res = requests.post(api_url, headers=headers, json={"raw": raw_msg}, timeout=15)
                    diag_info = f"Gmail API Status: {send_res.status_code}, Body: {send_res.text[:300]}"
                    _trace(f"[OAUTH_EMAIL] {diag_info}")
                    if send_res.status_code == 200:
                        return True
                    else:
                        _trace(f"[OAUTH_EMAIL] Failed via Gmail API ({send_res.status_code}): {send_res.text}")
                except Exception as api_err:
                    _trace(f"[OAUTH_EMAIL] API send exception: {api_err}")

        # 2. Fallback to standard SMTP (from DB settings or config.py)
        cur.execute("SELECT key, value FROM settings WHERE key IN ('smtp_user', 'smtp_pass', 'smtp_server', 'smtp_port')")
        db_smtp = {r['key']: r['value'] for r in cur.fetchall()}
        
        smtp_user = db_smtp.get('smtp_user') or EMAIL_USER
        smtp_pass = (db_smtp.get('smtp_pass') or EMAIL_PASS or '').replace(' ', '')
        smtp_host = db_smtp.get('smtp_server') or SMTP_SERVER or 'smtp.gmail.com'
        smtp_port = int(db_smtp.get('smtp_port') or SMTP_PORT or 587)
        
        print(f"[SMTP_EMAIL] Attempting SMTP fallback from {smtp_user} using host {smtp_host}")
        
        if not smtp_user or not smtp_pass:
            print("[SMTP_EMAIL] No valid SMTP credentials available.")
            return False

        import smtplib
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        
        if is_html:
            msg = MIMEMultipart('alternative')
            msg['Subject'] = subject
            msg['From'] = f"Autoride System <{smtp_user}>"
            msg['To'] = to_email
            msg.attach(MIMEText(body, 'html', 'utf-8'))
        else:
            msg = MIMEText(body)
            msg['Subject'] = subject
            msg['From'] = f"Autoride System <{smtp_user}>"
            msg['To'] = to_email

        # Try Port 587 STARTTLS first
        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=12) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
                print(f"[SMTP_EMAIL] Sent successfully via TLS from {smtp_user} to {to_email}")
                return True
        except Exception as tls_err:
            print(f"[SMTP_EMAIL] TLS {smtp_port} failed: {tls_err}, trying SSL 465 fallback...")
            try:
                with smtplib.SMTP_SSL(smtp_host, 465, timeout=12) as server:
                    server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
                    print(f"[SMTP_EMAIL] Sent successfully via SSL 465 from {smtp_user} to {to_email}")
                    return True
            except Exception as ssl_err:
                _trace(f"[SMTP_EMAIL] SSL 465 also failed: {ssl_err}")
                return False
                
    except Exception as e:
        import traceback as _tb
        _trace(f"[EMAIL_ERROR] Failed sending email: {e} -> {_tb.format_exc()[-500:]}")
        return False
    finally:
        if 'cur' in locals(): cur.close()


def generate_verification_email_html(otp: str, email: str = "") -> str:
    """Generates a professional, responsive HTML email template for email verification with official Autoride logo."""
    clean_otp = str(otp).strip()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Autoride Email Verification</title>
</head>
<body style="margin: 0; padding: 0; background-color: #f3f4f6; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; -webkit-font-smoothing: antialiased; color: #1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color: #f3f4f6; padding: 40px 16px;">
    <tr>
      <td align="center">
        <!-- Main Card Container -->
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width: 580px; background-color: #ffffff; border-radius: 16px; overflow: hidden; box-shadow: 0 4px 20px rgba(0, 0, 0, 0.07); border: 1px solid #e5e7eb;">
          
          <!-- Green Header Banner with Official Branding -->
          <tr>
            <td style="background: linear-gradient(135deg, #00c853 0%, #00b14f 50%, #007a36 100%); padding: 36px 32px; text-align: center;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td align="center">
                    <!-- Official Logo Badge -->
                    <table role="presentation" cellspacing="0" cellpadding="0" border="0" align="center" style="margin: 0 auto 14px auto;">
                      <tr>
                        <td align="center" valign="middle" style="background-color: #ffffff; width: 76px; height: 76px; border-radius: 50%; box-shadow: 0 4px 14px rgba(0, 0, 0, 0.16); border: 2px solid rgba(255, 255, 255, 0.6); padding: 6px;">
                          <img src="https://autoride-booking-system.vercel.app/Autoride-logo-nobg.png" alt="Autoride Logo" width="62" height="62" style="display: block; width: 62px; height: 62px; object-fit: contain; margin: 0 auto; border: 0;" />
                        </td>
                      </tr>
                    </table>
                    <h1 style="margin: 0; font-size: 26px; font-weight: 900; color: #ffffff; letter-spacing: -0.5px; text-transform: uppercase;">AUTORIDE</h1>
                    <p style="margin: 4px 0 0 0; font-size: 13px; color: rgba(255, 255, 255, 0.9); font-weight: 500; letter-spacing: 0.5px;">Premium Car Rental &amp; Mobility Solutions</p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Content Body -->
          <tr>
            <td style="padding: 36px 36px 28px 36px;">
              <h2 style="margin: 0 0 12px 0; font-size: 22px; font-weight: 800; color: #111827;">Verify Your Email Address</h2>
              <p style="margin: 0 0 18px 0; font-size: 15px; line-height: 1.6; color: #4b5563;">
                Thank you for creating an account with <strong>Autoride</strong>! To complete your registration and secure your profile, please enter the 6-digit verification code below:
              </p>

              <!-- OTP Code Display Box -->
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 28px 0;">
                <tr>
                  <td align="center" style="background: #f0fdf4; border: 2px dashed #00b14f; border-radius: 12px; padding: 24px 16px;">
                    <div style="font-size: 12px; font-weight: 700; text-transform: uppercase; color: #15803d; letter-spacing: 1.5px; margin-bottom: 8px;">Verification Code</div>
                    <div style="font-family: 'Courier New', Courier, monospace, sans-serif; font-size: 42px; font-weight: 900; letter-spacing: 10px; color: #007a36; line-height: 1.2; margin: 4px 0;">
                      {clean_otp}
                    </div>
                    <div style="font-size: 12.5px; color: #6b7280; margin-top: 8px;">
                      ⏱️ Valid for <strong>10 minutes</strong> &bull; One-time use only
                    </div>
                  </td>
                </tr>
              </table>

              <!-- Security Notice Callout -->
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color: #fefce8; border-left: 4px solid #eab308; border-radius: 6px; margin: 24px 0;">
                <tr>
                  <td style="padding: 14px 16px;">
                    <p style="margin: 0 0 4px 0; font-size: 13px; font-weight: 700; color: #854d0e;">
                      🛡️ Security Reminder
                    </p>
                    <p style="margin: 0; font-size: 12.5px; line-height: 1.5; color: #713f12;">
                      Never share this code with anyone. Autoride staff will never ask for your verification code via call, SMS, or chat.
                    </p>
                  </td>
                </tr>
              </table>

              <p style="margin: 20px 0 0 0; font-size: 13.5px; line-height: 1.5; color: #6b7280;">
                If you did not register for an account on Autoride, you can safely ignore this email. No changes will be made to your account.
              </p>
            </td>
          </tr>

          <!-- Divider -->
          <tr>
            <td style="padding: 0 36px;">
              <hr style="border: 0; border-top: 1px solid #e5e7eb; margin: 0;">
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="padding: 24px 36px 36px 36px; text-align: center; background-color: #fafafa;">
              <table role="presentation" cellspacing="0" cellpadding="0" border="0" align="center" style="margin: 0 auto 10px auto;">
                <tr>
                  <td align="center">
                    <img src="https://autoride-booking-system.vercel.app/Autoride-logo-nobg.png" alt="Autoride" width="38" height="38" style="display: block; width: 38px; height: 38px; object-fit: contain; margin: 0 auto; border: 0;" />
                  </td>
                </tr>
              </table>
              <p style="margin: 0 0 6px 0; font-size: 12.5px; font-weight: 700; color: #374151;">
                Autoride Car Rental Services
              </p>
              <p style="margin: 0 0 12px 0; font-size: 11.5px; color: #9ca3af; line-height: 1.5;">
                Fast, Safe, and Affordable Car Rentals Across the Region.<br>
                <a href="https://autoride-booking-system.vercel.app" target="_blank" style="color: #00b14f; text-decoration: none; font-weight: 600;">Visit Portal</a> &bull; 
                <a href="https://autoride-booking-system.vercel.app/#contact" target="_blank" style="color: #00b14f; text-decoration: none; font-weight: 600;">Help &amp; Support</a>
              </p>
              <p style="margin: 0; font-size: 11px; color: #9ca3af;">
                &copy; 2026 Autoride Company. All rights reserved.<br>
                This is an automated system email. Please do not reply directly to this message.
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def generate_password_reset_email_html(otp: str, full_name: str = "", email: str = "") -> str:
    """Generates a professional, responsive HTML email template for password reset OTP with official Autoride logo."""
    clean_code = str(otp).strip()
    display_name = full_name or "Valued Customer"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Autoride Password Reset Code</title>
</head>
<body style="margin: 0; padding: 0; background-color: #f3f4f6; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; -webkit-font-smoothing: antialiased; color: #1f2937;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color: #f3f4f6; padding: 40px 16px;">
    <tr>
      <td align="center">
        <!-- Main Card Container -->
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width: 580px; background-color: #ffffff; border-radius: 16px; overflow: hidden; box-shadow: 0 4px 20px rgba(0, 0, 0, 0.07); border: 1px solid #e5e7eb;">
          
          <!-- Green Header Banner -->
          <tr>
            <td style="background: linear-gradient(135deg, #00c853 0%, #00b14f 50%, #007a36 100%); padding: 36px 32px; text-align: center;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                <tr>
                  <td align="center">
                    <!-- Official Logo Badge -->
                    <table role="presentation" cellspacing="0" cellpadding="0" border="0" align="center" style="margin: 0 auto 14px auto;">
                      <tr>
                        <td align="center" valign="middle" style="background-color: #ffffff; width: 76px; height: 76px; border-radius: 50%; box-shadow: 0 4px 14px rgba(0, 0, 0, 0.16); border: 2px solid rgba(255, 255, 255, 0.6); padding: 6px;">
                          <img src="https://autoride-booking-system.vercel.app/Autoride-logo-nobg.png" alt="Autoride Logo" width="62" height="62" style="display: block; width: 62px; height: 62px; object-fit: contain; margin: 0 auto; border: 0;" />
                        </td>
                      </tr>
                    </table>
                    <h1 style="margin: 0; font-size: 26px; font-weight: 900; color: #ffffff; letter-spacing: -0.5px; text-transform: uppercase;">AUTORIDE</h1>
                    <p style="margin: 4px 0 0 0; font-size: 13px; color: rgba(255, 255, 255, 0.9); font-weight: 500; letter-spacing: 0.5px;">Account Security &amp; Password Recovery</p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Content Body -->
          <tr>
            <td style="padding: 36px 36px 28px 36px;">
              <h2 style="margin: 0 0 12px 0; font-size: 22px; font-weight: 800; color: #111827;">Password Reset Code</h2>
              <p style="margin: 0 0 16px 0; font-size: 15px; line-height: 1.6; color: #4b5563;">
                Hello <strong>{display_name}</strong>,
              </p>
              <p style="margin: 0 0 20px 0; font-size: 15px; line-height: 1.6; color: #4b5563;">
                We received a request to reset the password for your Autoride account ({email}). Please use your 6-digit verification code below to set your new password:
              </p>

              <!-- Verification Code Card -->
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="margin: 24px 0;">
                <tr>
                  <td align="center" style="background: #f0fdf4; border: 2px dashed #00b14f; border-radius: 12px; padding: 22px 16px;">
                    <div style="font-size: 12px; font-weight: 700; text-transform: uppercase; color: #15803d; letter-spacing: 1.5px; margin-bottom: 8px;">6-Digit Verification Code</div>
                    <div style="font-family: 'Courier New', Courier, monospace, sans-serif; font-size: 38px; font-weight: 900; letter-spacing: 8px; color: #007a36; line-height: 1.2;">
                      {clean_code}
                    </div>
                    <div style="font-size: 12px; color: #166534; margin-top: 8px; font-weight: 500;">
                      Expires in 15 minutes
                    </div>
                  </td>
                </tr>
              </table>

              <p style="margin: 0 0 20px 0; font-size: 14px; line-height: 1.6; color: #4b5563;">
                <strong>Next Step:</strong> Return to the Autoride app, enter this 6-digit code, and choose your new password. You will be signed in automatically once confirmed.
              </p>

              <!-- Warning Callout -->
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color: #fef2f2; border-left: 4px solid #ef4444; border-radius: 6px; margin: 24px 0;">
                <tr>
                  <td style="padding: 14px 16px;">
                    <p style="margin: 0 0 4px 0; font-size: 13px; font-weight: 700; color: #991b1b;">
                      🛡️ Didn't request this change?
                    </p>
                    <p style="margin: 0; font-size: 12.5px; line-height: 1.5; color: #7f1d1d;">
                      If you did not request a password reset, you can safely disregard this email. Your current password remains active and has not been modified.
                    </p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="padding: 24px 36px 36px 36px; text-align: center; background-color: #fafafa; border-top: 1px solid #e5e7eb;">
              <table role="presentation" cellspacing="0" cellpadding="0" border="0" align="center" style="margin: 0 auto 10px auto;">
                <tr>
                  <td align="center">
                    <img src="https://autoride-booking-system.vercel.app/Autoride-logo-nobg.png" alt="Autoride" width="38" height="38" style="display: block; width: 38px; height: 38px; object-fit: contain; margin: 0 auto; border: 0;" />
                  </td>
                </tr>
              </table>
              <p style="margin: 0 0 6px 0; font-size: 12.5px; font-weight: 700; color: #374151;">
                Autoride Car Rental Services
              </p>
              <p style="margin: 0 0 12px 0; font-size: 11.5px; color: #9ca3af;">
                <a href="https://autoride-booking-system.vercel.app" target="_blank" style="color: #00b14f; text-decoration: none; font-weight: 600;">Visit Portal</a> &bull; 
                <a href="https://autoride-booking-system.vercel.app/#login" target="_blank" style="color: #00b14f; text-decoration: none; font-weight: 600;">Sign In</a>
              </p>
              <p style="margin: 0; font-size: 11px; color: #9ca3af;">
                &copy; 2026 Autoride Company. All rights reserved.
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_verification_email(email: str, otp: str):
    """Sends a verification OTP via SMTP or OAuth with terminal fallback."""
    subject = "Autoride Email Verification - Your 6-Digit Code"
    html_body = generate_verification_email_html(otp, email)
    
    # TERMINAL FALLBACK (Log the code so the user can see it without real SMTP)
    print("\n" + "="*50)
    print(f"EMAIL VERIFICATION LOG")
    print(f"TO: {email}")
    print(f"CODE: {otp}")
    print("="*50 + "\n")

    send_email_notifications(email, subject, html_body, is_html=True)


temp_email_otps = {}

def save_email_otp(email: str, otp: str):
    """Persists OTP to database table so it survives across serverless lambdas and multi-worker processes."""
    clean_email = (email or '').strip().lower()
    clean_otp = str(otp or '').strip()
    temp_email_otps[clean_email] = clean_otp
    try:
        cur = get_cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_verification_otps (
                email VARCHAR(255) PRIMARY KEY,
                otp VARCHAR(10) NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
            );
        """)
        cur.execute("""
            INSERT INTO email_verification_otps (email, otp, created_at)
            VALUES (%s, %s, NOW())
            ON CONFLICT (email)
            DO UPDATE SET otp = EXCLUDED.otp, created_at = EXCLUDED.created_at;
        """, (clean_email, clean_otp))
        commit_db()
        print(f"[OTP] Successfully persisted OTP for {clean_email}")
    except Exception as e:
        print(f"[OTP ERROR] Failed to persist OTP for {clean_email}: {e}")

def verify_email_otp(email: str, otp: str) -> bool:
    """Verifies OTP from database with 24-hour expiration window, falling back to memory."""
    clean_email = (email or '').strip().lower()
    clean_otp = str(otp or '').strip()
    if not clean_email or not clean_otp:
        return False

    # 1. Database persistent check
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT otp, created_at 
            FROM email_verification_otps 
            WHERE LOWER(TRIM(email)) = %s
        """, (clean_email,))
        row = cur.fetchone()
        if row and row.get('otp'):
            db_otp = str(row['otp']).strip()
            if db_otp == clean_otp:
                created_at = row.get('created_at')
                if created_at:
                    from datetime import datetime, timezone, timedelta
                    now = datetime.now(timezone.utc)
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)
                    if now - created_at > timedelta(hours=24):
                        print(f"[OTP] Expired verification code for {clean_email}")
                        return False
                # Consume OTP so it cannot be reused
                try:
                    cur.execute("DELETE FROM email_verification_otps WHERE LOWER(TRIM(email)) = %s", (clean_email,))
                    commit_db()
                except Exception:
                    pass
                temp_email_otps.pop(clean_email, None)
                temp_email_otps.pop(email, None)
                return True
    except Exception as e:
        print(f"[OTP ERROR] Error verifying OTP in database for {clean_email}: {e}")

    # 2. In-memory fallback
    if temp_email_otps.get(clean_email) == clean_otp or temp_email_otps.get(email) == clean_otp:
        temp_email_otps.pop(clean_email, None)
        temp_email_otps.pop(email, None)
        return True

    return False


def send_receipt_email(email: str, details: dict):
    """Sends an HTML booking receipt email via SMTP."""
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText as MIMETextPart

    subject = 'Autoride Booking Receipt - Booking #' + str(details['id'])
    full_name = str(details.get('full_name', 'Customer'))
    brand = str(details.get('brand', ''))
    model_name = str(details.get('model', ''))
    start_date = str(details.get('start_date', ''))
    end_date = str(details.get('end_date', ''))
    booking_id = str(details['id'])
    total_price = float(details.get('total_price', 0) or 0)
    amount_paid = float(details.get('amount_paid', total_price) or total_price)
    base_price = float(details.get('base_price', 0) or 0)
    addon_price = float(details.get('addon_price', 0) or 0)
    insurance_price = float(details.get('insurance_price', 0) or 0)
    discount_amount = float(details.get('discount_amount', 0) or 0)
    balance_amount = float(details.get('balance_amount', 0) or 0)
    payment_type = str(details.get('payment_type', 'Full') or 'Full')
    insurance_text = str(details.get('insurance_type', 'Basic Protection') or 'Basic Protection')
    addons_raw = str(details.get('addons', '') or '')
    ref_num = str(details.get('reference_number', '') or 'N/A')
    method = str(details.get('method', 'N/A') or 'N/A')
    receipt_url = 'https://autoride-booking-system.vercel.app/api/bookings/' + booking_id + '/receipt'

    # Build breakdown rows for POS style receipt
    from datetime import datetime
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    html = (
        "<body style='margin:0;padding:20px;background:#f0f0f0;font-family:Arial,sans-serif;'>"
        "<div style='max-width:380px;margin:0 auto;background:#fff;padding:20px;color:#000;box-shadow:0 2px 10px rgba(0,0,0,0.1);'>"
        "<div style='text-align:center;margin-bottom:15px;'>"
        "<h2 style='margin:0;font-size:22px;letter-spacing:1px;text-transform:uppercase;'>AUTORIDE</h2>"
        "<p style='margin:2px 0 0;font-size:12px;'>Your ride, your way</p>"
        "</div>"
        
        "<div style='text-align:center;font-weight:bold;font-size:16px;margin:15px 0;border-top:1px dashed #000;border-bottom:1px dashed #000;padding:8px 0;letter-spacing:2px;'>"
        "INVOICE"
        "</div>"
        
        "<table width='100%' style='font-size:13px;margin-bottom:15px;line-height:1.4;'>"
        "<tr><td width='35%'>Booking No</td><td width='65%' style='text-align:right;'>" + booking_id + "</td></tr>"
        "<tr><td>Date</td><td style='text-align:right;'>" + now_str + "</td></tr>"
        "<tr><td>Customer</td><td style='text-align:right;'>" + full_name + "</td></tr>"
        "<tr><td>Rental Period</td><td style='text-align:right;'>" + start_date + " to " + end_date + "</td></tr>"
        "<tr><td>Vehicle</td><td style='text-align:right;'>" + brand + " " + model_name + "</td></tr>"
        "</table>"
        
        "<div style='border-top:1px dashed #000;margin:10px 0;'></div>"
        
        "<table width='100%' style='font-size:13px;margin-bottom:10px;'>"
        "<tr>"
        "<th style='text-align:left;padding-bottom:5px;width:65%;'>Item</th>"
        "<th style='text-align:center;padding-bottom:5px;width:10%;'>Qty</th>"
        "<th style='text-align:right;padding-bottom:5px;width:25%;'>Amount</th>"
        "</tr>"
        
        "<tr>"
        "<td style='padding:3px 0;'>Base Rental</td>"
        "<td style='text-align:center;padding:3px 0;'>1</td>"
        "<td style='text-align:right;padding:3px 0;'>" + '{:,.2f}'.format(base_price) + "</td>"
        "</tr>"
    )
    
    if addon_price > 0 and addons_raw and addons_raw != 'None':
        # Handle both JSON array format ["item"] and comma-separated format
        import json as _json
        try:
            parsed = _json.loads(addons_raw)
            addon_list = [str(a).strip() for a in parsed if str(a).strip()]
        except Exception:
            addon_list = [a.strip() for a in addons_raw.split(',') if a.strip()]
        for addon in addon_list:
            html += (
                "<tr>"
                "<td style='padding:3px 0;'>" + addon + "</td>"
                "<td style='text-align:center;padding:3px 0;'>1</td>"
                "<td style='text-align:right;padding:3px 0;'>" + '{:,.2f}'.format(addon_price / max(1, len(addon_list))) + "</td>"
                "</tr>"
            )
            
    if insurance_price > 0:
        html += (
            "<tr>"
            "<td style='padding:3px 0;'>Insurance</td>"
            "<td style='text-align:center;padding:3px 0;'>1</td>"
            "<td style='text-align:right;padding:3px 0;'>" + '{:,.2f}'.format(insurance_price) + "</td>"
            "</tr>"
        )
        
    if discount_amount > 0:
        html += (
            "<tr>"
            "<td style='padding:3px 0;'>Discount</td>"
            "<td style='text-align:center;padding:3px 0;'></td>"
            "<td style='text-align:right;padding:3px 0;'>-" + '{:,.2f}'.format(discount_amount) + "</td>"
            "</tr>"
        )
        
    html += (
        "</table>"
        "<div style='border-top:1px dashed #000;margin:10px 0;'></div>"
        
        "<table width='100%' style='font-size:14px;margin-bottom:15px;'>"
        "<tr>"
        "<td><strong>TOTAL (PHP)</strong></td>"
        "<td style='text-align:right;'><strong>" + '{:,.2f}'.format(total_price) + "</strong></td>"
        "</tr>"
    )
    
    if payment_type == 'Downpayment' and balance_amount > 0:
        html += (
            "<tr>"
            "<td style='padding-top:5px;font-size:13px;'>Paid Now (20%)</td>"
            "<td style='text-align:right;padding-top:5px;font-size:13px;'>" + '{:,.2f}'.format(amount_paid) + "</td>"
            "</tr>"
            "<tr>"
            "<td style='padding-top:3px;font-size:13px;'>Balance</td>"
            "<td style='text-align:right;padding-top:3px;font-size:13px;'>" + '{:,.2f}'.format(balance_amount) + "</td>"
            "</tr>"
        )
    else:
        html += (
            "<tr>"
            "<td style='padding-top:5px;font-size:13px;'>Amount Paid</td>"
            "<td style='text-align:right;padding-top:5px;font-size:13px;'>" + '{:,.2f}'.format(amount_paid) + "</td>"
            "</tr>"
        )
        
    html += (
        "</table>"
        "<div style='border-top:1px dashed #000;margin:10px 0;'></div>"
        
        "<table width='100%' style='font-size:13px;margin-bottom:20px;'>"
        "<tr><td style='width:40%;'>Payment Method</td><td style='text-align:right;'>" + method + "</td></tr>"
        "<tr><td style='width:40%;vertical-align:top;'>Reference No</td><td style='text-align:right;word-break:break-all;'>" + ref_num + "</td></tr>"
        "</table>"
        
        "<div style='text-align:center;margin:25px 0 15px;'>"
        "<p style='margin:0 0 5px;font-size:13px;'>Please Come Again</p>"
        "<p style='margin:0;font-size:11px;color:#555;'>autoride-booking-system.vercel.app</p>"
        "</div>"
        
        "<div style='text-align:center;margin-top:20px;'>"
        "<a href='" + receipt_url + "' style='display:inline-block;border:1px solid #000;color:#000;text-decoration:none;padding:8px 15px;font-size:12px;text-transform:uppercase;'>Download PDF</a>"
        "</div>"
        
        "</div>"
        "</body>"
    )

    print('RECEIPT EMAIL - TO: ' + email + ' BOOKING: #' + booking_id)
    send_email_notifications(email, subject, html, is_html=True)


@app.route("/")
@app.route('/api/')
def home():

    return "Autoride backend running"



def _validate_person_name_py(val, label="Name", required=True, is_middle=False, require_full=False):
    import re
    trimmed = re.sub(r'\s+', ' ', (val or '').strip())
    if not trimmed:
        if required:
            return False, f"{label} is required.", ""
        return True, None, ""
    min_len = 1 if is_middle else (5 if require_full else 2)
    max_len = 70 if require_full else 50
    if len(trimmed) < min_len:
        return False, f"{label} must be at least {min_len} characters.", trimmed
    if len(trimmed) > max_len:
        return False, f"{label} cannot exceed {max_len} characters.", trimmed
    if not re.match(r"^[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u00FF\u00D1\u00F1\s.,'-]+$", trimmed):
        return False, f"{label} may only contain letters, spaces, hyphens, and periods.", trimmed
    if not re.match(r"^[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u00FF\u00D1\u00F1]", trimmed):
        return False, f"{label} must start with a valid letter.", trimmed
    if re.search(r"([A-Za-z\u00D1\u00F1])\1\1", trimmed, re.IGNORECASE):
        return False, f"{label} contains invalid repeating characters (e.g., 'aaa'). Please enter a real name.", trimmed
    letters_only = re.sub(r"[^A-Za-z]", "", trimmed).lower()
    if re.search(r"(..)\1\1", letters_only) or re.search(r"(...)\1\1", letters_only):
        return False, f"{label} appears to contain repetitive or gibberish text.", trimmed
    words = [w for w in trimmed.split(' ') if w]
    for w in words:
        w_clean = re.sub(r"[.,'-]", "", w)
        if len(w_clean) > 20:
            return False, f"Each word in {label} cannot exceed 20 characters.", trimmed
        if len(w_clean) >= 4 and not re.search(r"[aeiouyAEIOUY\u00C0-\u00FF]", w_clean):
            return False, f"{label} contains an unrecognizable word ('{w}'). Please enter a valid name.", trimmed
        if len(w_clean) >= 5 and re.match(r"^[aeiouAEIOU]+$", w_clean):
            return False, f"{label} contains an invalid vowel sequence ('{w}').", trimmed
    if require_full:
        meaningful = [w for w in words if len(re.sub(r"[^A-Za-z]", "", w)) >= 2]
        if len(words) < 2 or len(meaningful) < 2:
            return False, f"Please enter both First Name and Last Name for {label}.", trimmed
        if len(set(w.lower() for w in words)) == 1:
            return False, f"{label} cannot have identical first and last names.", trimmed
    return True, None, trimmed


def _validate_phone_ph_py(val, label="Phone number"):
    import re
    raw = (val or '').strip()
    if not raw:
        return False, f"{label} is required.", ""
    cleaned = re.sub(r"[\s\-\(\)\.]", "", raw)
    if cleaned.startswith('+63'):
        cleaned = '0' + cleaned[3:]
    elif cleaned.startswith('63') and len(cleaned) in (10, 11, 12):
        cleaned = '0' + cleaned[2:]

    is_mobile = bool(re.match(r"^09\d{9}$", cleaned))
    is_landline_area = bool(re.match(r"^0[2-8]\d{7,8}$", cleaned))
    is_landline_local = bool(re.match(r"^[2-8]\d{6,7}$", cleaned))

    if not (is_mobile or is_landline_area or is_landline_local):
        return False, f"{label} must be a valid 11-digit mobile number (e.g., 09171234567) or Philippine landline/telephone number (e.g., (02) 8XXX-XXXX or 049-XXX-XXXX).", cleaned

    if re.search(r"(\d)\1{4,}", cleaned):
        return False, f"Invalid {label.lower()}. Repeating or dummy numbers (like {cleaned}) are not allowed.", cleaned

    sub = cleaned[2:] if cleaned.startswith('0') else cleaned
    if sub in ('123456789', '987654321', '012345678', '12345678', '87654321', '1234567', '7654321') or re.search(r"(..)\1{3,}", sub) or re.search(r"(\d{3})\1{2}", sub):
        return False, f"Invalid {label.lower()}. Please enter an active, real phone or telephone number.", cleaned

    return True, None, cleaned


def _validate_lto_license_py(val):
    import re
    cleaned = (val or '').strip().upper()
    if not cleaned:
        return False, "License Number is required.", ""
    if not re.match(r"^[A-Z]\d{2}-\d{2}-\d{6}$", cleaned):
        return False, "Invalid LTO License format. Must be 1 letter + 2 digits - 2 digits - 6 digits (e.g., N01-23-456789).", cleaned
    parts = cleaned.split('-')
    if parts[0][1:] == '00':
        return False, f"Invalid LTO agency code ({parts[0]}). Cannot be 00.", cleaned
    serial = parts[2]
    if re.match(r"^(\d)\1{5}$", serial) or serial in ('123456', '654321', '012345'):
        return False, f"Invalid LTO serial number ({serial}). Dummy or repeating numbers are not allowed.", cleaned
    return True, None, cleaned


def _validate_driver_dob_py(val):
    if not val or val in ('null', 'undefined'):
        return False, "Date of Birth is required."
    try:
        dob_str = str(val).split('T')[0]
        dob = datetime.strptime(dob_str, '%Y-%m-%d').date()
    except Exception:
        return False, "Invalid Date of Birth format."
    today = datetime.now().date()
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    if age < 18:
        return False, "You must be at least 18 years old to rent or drive a vehicle."
    if age > 75 or dob.year < (today.year - 75):
        return False, f"Invalid Date of Birth ({dob.year}). Driver age must be between 18 and 75 years old."
    return True, None


def _validate_license_expiry_py(val):
    if not val or val in ('null', 'undefined'):
        return False, "License Expiry Date is required."
    try:
        exp_str = str(val).split('T')[0]
        exp = datetime.strptime(exp_str, '%Y-%m-%d').date()
    except Exception:
        return False, "Invalid Expiry Date format."
    today = datetime.now().date()
    if exp <= today:
        return False, "Your driver's license is expired. Please provide an active, unexpired license."
    max_year = today.year + 11
    if exp.year > max_year:
        return False, f"Invalid Expiry Date ({exp.year}). LTO driver's licenses are valid for up to 10 years only (max year {today.year + 10})."
    return True, None


def _validate_address_py(val, label="Address", min_len=5, max_len=150):
    import re
    trimmed = re.sub(r'\s+', ' ', (val or '').strip())
    if not trimmed:
        return False, f"{label} is required.", ""
    if len(trimmed) < min_len:
        return False, f"{label} must be at least {min_len} characters.", trimmed
    if len(trimmed) > max_len:
        return False, f"{label} cannot exceed {max_len} characters.", trimmed
    if not re.search(r"[A-Za-z]{2,}", trimmed):
        return False, f"Please enter a valid {label.lower()} containing letters.", trimmed
    if re.search(r"([A-Za-z])\1\1", trimmed, re.IGNORECASE) or re.search(r"(.)\1{4,}", trimmed):
        return False, f"{label} contains invalid repeating characters. Please enter a real location.", trimmed
    if any(len(w) > 28 for w in trimmed.split(' ')):
        return False, f"{label} contains an unusually long word. Please enter a valid address or place.", trimmed
    return True, None, trimmed


@app.route('/register', methods=['POST'])
@app.route('/api/register', methods=['POST'])
def register():

    if request.is_json:
        data = request.json or {}
        first_name = data.get('first_name')
        middle_name = data.get('middle_name', '')
        last_name = data.get('last_name')
        email = data.get('email')
        password = data.get('password')
        confirm_password = data.get('confirm_password')
    else:
        first_name = request.form.get('first_name')
        middle_name = request.form.get('middle_name', '')
        last_name = request.form.get('last_name')
        email = request.form.get('email')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')

    ok_em, err_em = validate_registration_email(email)
    if not ok_em:
        return jsonify({"error": err_em}), 400

    if confirm_password is not None and str(confirm_password).strip():
        if password != confirm_password:
            return jsonify({"error": "Passwords do not match."}), 400

    ok_pw, err_pw = validate_password_complexity(password)
    if not ok_pw:
        return jsonify({"error": err_pw}), 400

    ok_fn, err_fn, first_name = _validate_person_name_py(first_name, "First name", required=True)
    if not ok_fn:
        return jsonify({"error": err_fn}), 400

    if middle_name and middle_name.strip():
        ok_mn, err_mn, middle_name = _validate_person_name_py(middle_name, "Middle name", required=False, is_middle=True)
        if not ok_mn:
            return jsonify({"error": err_mn}), 400
    else:
        middle_name = ''

    ok_ln, err_ln, last_name = _validate_person_name_py(last_name, "Last name", required=True)
    if not ok_ln:
        return jsonify({"error": err_ln}), 400

    if first_name.lower() == last_name.lower():
        return jsonify({"error": "First name and Last name cannot be identical."}), 400



    try:

        cur = get_cursor()

        cur.execute("SELECT id FROM users WHERE email=%s", (email,))

        if cur.fetchone():

            return jsonify({"error": "Email already registered"}), 409



        # Handle optional license file during registration

        license_url = None

        is_verified = 0

        if 'license' in request.files:

            file = request.files['license']

            if file.filename != '':

                _img_err = reject_non_image(file, 'License'); 

                if _img_err: return _img_err

                filename = secure_filename(f"reg_license_{int(datetime.now().timestamp())}_{file.filename}")

                filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

                file.save(filepath)

                license_url = f"/uploads/{filename}"

                is_verified = 1 # Pending



        import random

        clean_email = (email or '').strip().lower()
        otp = str(random.randint(100000, 999999))
        save_email_otp(clean_email, otp)

        hashed_pw = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

        cur.execute("""
            INSERT INTO users(first_name, middle_name, last_name, email, password, is_email_verified, is_verified, license_image_url, role)
            VALUES(%s, %s, %s, %s, %s, False, %s, %s, 'customer')
            RETURNING id
        """, (first_name, middle_name, last_name, clean_email, hashed_pw, is_verified, license_url))

        user_id = cur.fetchone()['id']

        commit_db()

        send_verification_email(clean_email, otp)



        return jsonify({

            "message": "Registration successful. Please verify your email.",

            "user_id": user_id,

            "verification_required": True

        }), 201

    except Exception as e:
        import traceback as _tb
        err_detail = _tb.format_exc()
        print(f"ERROR in admin_login: {err_detail}")
        return jsonify({"error": str(e), "detail": err_detail[-500:]}), 500



@app.route('/health')
@app.route('/health/')
@app.route('/api/health')
@app.route('/api/health/')
def health_check():
    """Quick DB connectivity test - call /api/health to debug Vercel"""
    try:
        cur = get_cursor()
        cur.execute("SELECT 1 AS ok")
        row = cur.fetchone()
        cur.close()
        return jsonify({"status": "ok", "db": "connected", "row": dict(row) if row else None}), 200
    except Exception as e:
        import traceback as _tb
        return jsonify({"status": "error", "db": str(e), "detail": _tb.format_exc()[-1000:]}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/user/forgot-password', methods=['POST'])
@app.route('/api/user/forgot-password', methods=['POST'])
def user_forgot_password():
    """Forgot password endpoint for customers. Generates a 6-digit OTP and emails it without altering user's password."""
    data = request.get_json(silent=True) or {}
    email = data.get('email', '').strip().lower()
    if not email or len(email) > 60:
        return jsonify({'error': 'A valid email address (max 60 characters) is required'}), 400
        
    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, auth_provider, password, is_frozen, freeze_reason FROM users WHERE LOWER(email) = %s", (email,))
        user = cur.fetchone()
        
        if not user:
            return jsonify({'error': 'No account found with this email address.'}), 404
            
        if user.get('auth_provider') == 'google' and not user.get('password'):
            return jsonify({'error': 'This account was registered using Google Sign-In. Please sign in with Google.'}), 400

        if user.get('is_frozen'):
            reason = user.get('freeze_reason') or 'Your account has been suspended. Please contact support.'
            return jsonify({'error': f'Account Suspended: {reason}'}), 403

        # Generate secure random 6-digit OTP
        import random
        otp = f"{random.randint(100000, 999999):06d}"
        
        # Save OTP to PostgreSQL table
        save_email_otp(email, otp)
        
        # Prepare responsive HTML email
        subject = f"Autoride Password Reset Code: {otp}"
        html_message = generate_password_reset_email_html(otp, user.get('full_name') or '', email)
        
        try:
            email_sent = send_email_notifications(email, subject, html_message, is_html=True)
        except Exception as e_err:
            print(f"[FORGOT_PW] Email sending exception: {e_err}")
            email_sent = False
            
        if not email_sent:
            return jsonify({
                'error': 'Failed to send verification email. The email delivery service could not deliver the email. Please try again or contact support.'
            }), 500

        print(f"[FORGOT_PW] Verification OTP {otp} sent successfully to {email}")
        
        return jsonify({
            'message': 'A 6-digit verification code has been sent to your email inbox.',
            'email': email
        }), 200
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/reset-password-otp', methods=['POST'])
@app.route('/api/user/reset-password-otp', methods=['POST'])
def user_reset_password_otp():
    """Verifies the 6-digit password reset OTP and sets the new password."""
    data = request.get_json(silent=True) or {}
    email = data.get('email', '').strip().lower()
    otp = str(data.get('otp', '')).strip()
    new_password = str(data.get('new_password', '')).strip()

    if not email or len(email) > 60:
        return jsonify({'error': 'A valid email address is required'}), 400
    if not otp or len(otp) != 6 or not otp.isdigit():
        return jsonify({'error': 'Please enter a valid 6-digit verification code'}), 400
    if not new_password:
        return jsonify({'error': 'New password is required'}), 400

    # Password complexity checks
    import re
    if len(new_password) < 8 or len(new_password) > 64:
        return jsonify({'error': 'Password must be between 8 and 64 characters long'}), 400
    if not re.search(r'[A-Z]', new_password):
        return jsonify({'error': 'Password must contain at least one uppercase letter (A-Z)'}), 400
    if not re.search(r'[a-z]', new_password):
        return jsonify({'error': 'Password must contain at least one lowercase letter (a-z)'}), 400
    if not re.search(r'[0-9]', new_password):
        return jsonify({'error': 'Password must contain at least one number (0-9)'}), 400
    if not re.search(r'[^A-Za-z0-9]', new_password):
        return jsonify({'error': 'Password must contain at least one special character (!@#$%^&*)'}), 400

    # Verify OTP
    if not verify_email_otp(email, otp):
        return jsonify({'error': 'Invalid or expired verification code. Please request a new code.'}), 400

    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, full_name, email, is_verified, is_frozen, freeze_reason, 
                   profile_picture, license_image_url, phone, is_regular_customer, regular_customer_manual
            FROM users 
            WHERE LOWER(email) = %s
        """, (email,))
        user = cur.fetchone()

        if not user:
            return jsonify({'error': 'User account not found'}), 404

        if user.get('is_frozen'):
            reason = user.get('freeze_reason') or 'Your account has been suspended.'
            return jsonify({'error': f'Account Suspended: {reason}'}), 403

        import bcrypt
        hashed_pw = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        cur.execute("UPDATE users SET password = %s WHERE id = %s", (hashed_pw, user['id']))
        commit_db()

        print(f"[RESET_PW] Password successfully updated for user {user['id']} ({email})")

        return jsonify({
            'message': 'Password reset successfully!',
            'user': {
                'id': user['id'],
                'fullName': user.get('full_name'),
                'email': user.get('email'),
                'isVerified': user.get('is_verified', 0),
                'profile_picture': user.get('profile_picture'),
                'license_image_url': user.get('license_image_url'),
                'phone': user.get('phone'),
                'is_regular_customer': bool(user.get('is_regular_customer', False)),
                'regular_customer_manual': bool(user.get('regular_customer_manual', False))
            }
        }), 200

    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/login', methods=['POST'])
@app.route('/api/login', methods=['POST'])
def login():
    data = request.json or {}
    email = (data.get('email') or '').strip().lower()[:100]
    password = (data.get('password') or '').strip()

    if not email or not password:
        return jsonify({"error": "Missing credentials"}), 400

    if len(password) > 128:
        return jsonify({"error": "Password exceeds maximum length"}), 400

    # 1. Email format check
    if not is_valid_email(email):
        return jsonify({"error": "Please enter a valid email address."}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, password, is_frozen, freeze_reason, is_email_verified, is_verified, auth_provider, phone, profile_picture, role, COALESCE(license_image_url, license_image) as license_image_url FROM users WHERE LOWER(TRIM(email))=%s", (email,))
        user_row = cur.fetchone()
        user = None
        if user_row:
            stored = user_row['password'] or ''
            # Support legacy plain-text passwords (auto-upgrade on next login)
            try:
                pw_ok = bcrypt.checkpw(password.encode('utf-8'), stored.encode('utf-8'))
            except Exception:
                pw_ok = (stored == password)
                if pw_ok:
                    # Upgrade to bcrypt hash
                    new_hash = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                    cur.execute("UPDATE users SET password=%s WHERE id=%s", (new_hash, user_row['id']))
                    commit_db()
            if pw_ok:
                user = user_row
                try:
                    cur.execute("UPDATE users SET force_logout_at = NULL WHERE id = %s", (user['id'],))
                    commit_db()
                except Exception as fle:
                    print(f"WARN login: reset force_logout_at failed: {fle}")

        

        if user:

            # Option A: Block Partner / Staff / Consignor accounts from customer portal
            user_role = (user.get('role') or 'customer').lower()
            if user_role in ['consignor', 'admin', 'super_admin', 'superadmin', 'staff']:
                portal_name = "Consignor Portal" if user_role == 'consignor' else "Admin Portal"
                return jsonify({
                    "error": "Staff/Partner Account",
                    "reason": f"This email is registered as an official {user_role.replace('_', ' ').title()} account. Please log in through the {portal_name}, or use a separate customer account for personal rentals."
                }), 403

            # Check Email Verification Status
            if not user.get('is_email_verified'):
                try:
                    import random
                    fresh_otp = str(random.randint(100000, 999999))
                    save_email_otp(email, fresh_otp)
                    send_verification_email(email, fresh_otp)
                except Exception as otp_err:
                    print(f"WARN login: failed to auto-send OTP: {otp_err}")

                return jsonify({
                    "error": "Email not verified", 
                    "verification_required": True,
                    "email": email
                }), 403



            if user.get('is_frozen'):

                reason = user.get('freeze_reason') or 'Your account has been suspended by an administrator.'

                return jsonify({"error": "Account Frozen", "reason": reason}), 403

            # Block login if license is pending verification
            if user.get('is_verified') == 1:
                return jsonify({
                    "error": "License pending verification",
                    "reason": "Your license is currently under review. Please wait for admin verification before logging in."
                }), 403
                
            return jsonify({

                "message": "login success", 

                "user_id": user['id'], 

                "full_name": user['full_name'],

                "is_verified": user.get('is_verified', 0),

                "profile_picture": user.get('profile_picture'),

                "license_image_url": user.get('license_image_url'),
                "phone": user.get('phone'),
                "is_regular_customer": bool(user.get('is_regular_customer', False)),
                "regular_customer_manual": bool(user.get('regular_customer_manual', False))
            }), 200

        else:

            return jsonify({"error": "Invalid credentials"}), 401

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/admin/verify-action', methods=['POST'])
@app.route('/api/admin/verify-action', methods=['POST'])
def admin_verify_user():
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}

    user_id = data.get('user_id')

    status = data.get('status') # 2 for Verified, 0 for Rejected

    admin_id = data.get('admin_id')

    

    if not user_id or status is None:

        return jsonify({"error": "Missing parameters"}), 400

    # Ensure correct types
    try:
        user_id = int(user_id)
        status  = int(status)
    except (ValueError, TypeError) as e:
        return jsonify({"error": f"Invalid parameter types: {e}"}), 400

    if status not in (0, 1, 2):
        return jsonify({"error": "Invalid status: must be 2 (Verified), 1 (Pending), or 0 (Rejected)"}), 400

    # Use a fresh direct connection - bypasses g.db_conn / PgBouncer state issues
    import psycopg as _psycopg
    from config import SUPABASE_DB_URL as _DB_URL
    from psycopg.rows import dict_row as _dict_row
    conn = None
    try:
        conn = _psycopg.connect(conninfo=_DB_URL)
        cur = conn.cursor(row_factory=_dict_row)

        cur.execute("UPDATE users SET is_verified = %s WHERE id = %s", (status, user_id))
        rows_updated = cur.rowcount

        # Verify before commit
        cur.execute("SELECT is_verified FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()

        conn.commit()

        # Verify after commit on same connection
        cur.execute("SELECT is_verified FROM users WHERE id = %s", (user_id,))
        row2 = cur.fetchone()

        cur.close()
        conn.close()
        conn = None

        # Log activity
        if admin_id:
            try:
                log_cur = get_cursor()
                log_cur.execute("SELECT username FROM admins WHERE id = %s", (admin_id,))
                admin_row = log_cur.fetchone()
                admin_name = admin_row['username'] if admin_row else f"Admin {admin_id}"
                action_text = "Approved User Verification" if status == 2 else "Rejected User Verification"
                log_activity(admin_id, admin_name, action_text, "user", user_id)
            except Exception as log_err:
                print(f"WARN verify-action: activity log failed: {log_err}")

        # Send notifications
        if status == 2:
            notification_service.notify_user(
                user_id,
                "License Approved",
                "Your driver's license has been verified! You can now book vehicles on Autoride.",
                'license_approved'
            )
            # Stamp force_logout_at so the customer app force-logs out and re-logs in with fresh status
            try:
                import psycopg as _psycopg2
                conn2 = _psycopg2.connect(conninfo=_DB_URL)
                cur2 = conn2.cursor()
                cur2.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS force_logout_at TIMESTAMPTZ DEFAULT NULL")
                cur2.execute("UPDATE users SET force_logout_at = NOW() WHERE id = %s", (user_id,))
                conn2.commit()
                cur2.close()
                conn2.close()
            except Exception as fle:
                print(f"WARN: force_logout_at stamp failed: {fle}")
        elif status == 0:
            notification_service.notify_user(
                user_id,
                "License Rejected",
                "Your driver's license was not approved. Please re-upload a valid document through the app.",
                'license_rejected'
            )

        return jsonify({"message": f"User status updated to {status}", "rows_updated": rows_updated}), 200

    except Exception as e:
        print(f"ERROR verify-action: {e}")
        if conn:
            try: conn.rollback()
            except Exception: pass
            try: conn.close()
            except Exception: pass

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/user/verify-status', methods=['GET'])
@app.route('/api/user/verify-status', methods=['GET'])
def check_verify_status():

    user_id = request.args.get('user_id')

    if not user_id: return jsonify({"error": "Missing user_id"}), 400
    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        # Force read from primary (not replica) to avoid stale reads after admin approval
        cur.execute("SET TRANSACTION READ WRITE")

        cur.execute("SELECT is_verified, license_image_url, force_logout_at, is_regular_customer, regular_customer_manual FROM users WHERE id = %s", (user_id,))

        user = cur.fetchone()

        if not user: return jsonify({"error": "User not found"}), 404

        result = dict(user)
        # Check auto-qualification for regular customer
        is_reg = bool(result.get('is_regular_customer'))
        if not is_reg:
            try:
                cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify')")
                st_map = {r['key']: r['value'] for r in cur.fetchall()}
                if st_map.get('regular_customer_auto_qualify', 'true').lower() == 'true':
                    threshold = int(st_map.get('regular_customer_min_bookings', 3))
                    cur.execute("SELECT COUNT(*) as cnt FROM bookings WHERE user_id = %s AND status = 'Completed'", (user_id,))
                    row_cnt = cur.fetchone()
                    if row_cnt and row_cnt['cnt'] >= threshold:
                        cur.execute("UPDATE users SET is_regular_customer = TRUE WHERE id = %s", (user_id,))
                        commit_db()
                        is_reg = True
            except Exception as e_auto:
                print(f"[WARN] check_verify_status auto-qualify check: {e_auto}")
        result['is_regular_customer'] = is_reg
        result['regular_customer_manual'] = bool(result.get('regular_customer_manual'))
        if result.get('force_logout_at'):
            result['force_logout_at'] = result['force_logout_at'].isoformat()
        return jsonify(result), 200

    except Exception as e: return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/user/upload-license', methods=['POST'])
@app.route('/api/user/upload-license', methods=['POST'])
def upload_license():

    user_id = request.form.get('user_id')

    if not user_id: return jsonify({"error": "User ID required"}), 400

    cur = get_cursor()
    cur.execute("SELECT first_name, last_name, full_name, phone, profile_picture FROM users WHERE id = %s", (user_id,))
    u_profile = cur.fetchone()
    if not u_profile:
        return jsonify({'error': 'User not found'}), 404

    # Check whether Super Admin requires live selfie / profile picture
    cur.execute("SELECT value FROM settings WHERE key = 'require_live_selfie'")
    req_selfie_row = cur.fetchone()
    req_selfie = (req_selfie_row.get('value', 'true') if req_selfie_row else 'true').lower() == 'true'

    missing_fields = []
    p_name = (u_profile.get('first_name') or u_profile.get('full_name') or '').strip()
    p_phone = (u_profile.get('phone') or '').strip()
    p_pic = (u_profile.get('profile_picture') or '').strip()

    if not p_name:
        missing_fields.append('Full Name')
    if not p_phone or len(p_phone) < 7:
        missing_fields.append('Phone Number')
    if req_selfie and (not p_pic or p_pic in ('null', 'undefined')):
        missing_fields.append('Profile Picture')

    if missing_fields:
        return jsonify({
            'error': f"Please complete your profile ({', '.join(missing_fields)}) before uploading driver's license."
        }), 400

    if 'license' not in request.files:

        return jsonify({"error": "No file uploaded"}), 400

        

    file = request.files['license']

    if file.filename == '':

        return jsonify({"error": "No selected file"}), 400

    _img_err = reject_non_image(file, "Driver's license")
    if _img_err:
        return _img_err

        

    try:

        cur = get_cursor()

        filename = f"license_{user_id}_{int(datetime.now().timestamp())}.jpg"

        

        # Upload to Supabase Storage instead of local disk

        file_data = file.read()

        try:

            res = supabase.storage.from_('uploads').upload(

                path=filename,

                file=file_data,

                file_options={"content-type": "image/jpeg", "upsert": "true"}

            )

        except Exception as storage_exc:

            print(f"[upload_license] Supabase storage error for user {user_id}: {storage_exc}")

            return jsonify({"error": "Failed to upload license image. Please try again."}), 500

        

        # Get public URL

        url = supabase.storage.from_('uploads').get_public_url(filename)

        

        # Check previous is_verified status to see if it is a re-upload after rejection
        cur.execute("SELECT is_verified, license_image_url FROM users WHERE id = %s", (user_id,))
        user_row = cur.fetchone()
        prev_is_verified = user_row['is_verified'] if user_row else 0
        has_existing_license = bool(user_row['license_image_url']) if user_row else False
        is_reupload = (prev_is_verified == 0 and has_existing_license)

        # is_verified = 1 means 'Pending Review'
        cur.execute("UPDATE users SET license_image_url = %s, is_verified = 1 WHERE id = %s", (url, user_id))
        commit_db()

        # Notify admins
        try:
            cur.execute("SELECT full_name FROM users WHERE id = %s", (user_id,))
            u = cur.fetchone()
            uname = u['full_name'] if u else f'User #{user_id}'
            
            if is_reupload:
                title = "Re-uploaded License for Review"
                msg = f"⚠️ RE-UPLOAD: {uname} has re-uploaded their driver's license after rejection. Awaiting review."
            else:
                title = "License Uploaded for Review"
                msg = f"{uname} has uploaded a driver's license and is awaiting verification."

            notification_service.notify_admins_inapp(
                title,
                msg,
                'admin_license_upload',
                type='license',
                user_id=user_id
            )
        except Exception as notif_err:
            print(f"License upload admin notification error: {notif_err}")

        return jsonify({"message": "License uploaded for verification", "url": url}), 200

    except Exception as e:

        import traceback as _tb
        print(f"[upload_license] Unexpected error: {_tb.format_exc()}")

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/users', methods=['GET'])

@app.route('/admin/pending-verifications', methods=['GET'])
@app.route('/api/admin/users', methods=['GET'])
@app.route('/api/admin/pending-verifications', methods=['GET'])
def admin_list_users():

    status = request.args.get('status')

    if 'pending-verifications' in request.path:

        status = 'pending'

        


    try:

        cur = get_cursor()

        if status == 'pending':

            # is_verified = 1 is Pending

            cur.execute("""
                SELECT u.id, COALESCE(ld.full_name, u.full_name) AS full_name, u.email, u.phone,
                       u.profile_picture,
                       COALESCE(ld.license_front_url, u.license_image_url) AS license_image,
                       COALESCE(ld.license_number, u.license_number) AS license_number,
                       COALESCE(CAST(ld.expiry_date AS TEXT), CAST(u.license_expiry AS TEXT)) AS license_expiry,
                       COALESCE(ld.license_class, u.license_type) AS license_type,
                       ld.license_back_url, COALESCE(ld.address, ld.issuing_country_state) AS address, COALESCE(ld.address, ld.issuing_country_state) AS issuing_country_state, 
                       CAST(ld.date_of_birth AS TEXT) AS date_of_birth, ld.emergency_contact_name, 
                       ld.emergency_contact_phone, ld.emergency_contact_relationship,
                       u.is_verified, CAST(u.created_at AS TEXT) AS created_at
                FROM users u
                LEFT JOIN license_details ld ON u.id = ld.user_id
                WHERE u.is_verified = 1
                  AND COALESCE(u.role, 'user') NOT IN ('admin', 'super_admin', 'superadmin', 'staff', 'consignor')
                ORDER BY u.id DESC
            """)
        else:
            cur.execute("""
                SELECT u.id, COALESCE(ld.full_name, u.full_name) AS full_name, u.email, u.phone,
                       u.profile_picture,
                       COALESCE(ld.license_front_url, u.license_image_url) AS license_image,
                       COALESCE(ld.license_number, u.license_number) AS license_number,
                       COALESCE(CAST(ld.expiry_date AS TEXT), CAST(u.license_expiry AS TEXT)) AS license_expiry,
                       COALESCE(ld.license_class, u.license_type) AS license_type,
                       ld.license_back_url, COALESCE(ld.address, ld.issuing_country_state) AS address, COALESCE(ld.address, ld.issuing_country_state) AS issuing_country_state, 
                       CAST(ld.date_of_birth AS TEXT) AS date_of_birth, ld.emergency_contact_name, 
                       ld.emergency_contact_phone, ld.emergency_contact_relationship,
                       u.is_verified, CAST(u.created_at AS TEXT) AS created_at
                FROM users u
                LEFT JOIN license_details ld ON u.id = ld.user_id
                WHERE COALESCE(u.role, 'user') NOT IN ('admin', 'super_admin', 'superadmin', 'staff', 'consignor')
                ORDER BY u.id DESC
            """)

        

        users = cur.fetchall()

        result = []
        for u in users:
            d = dict(u)
            if d.get('license_expiry'):
                d['license_expiry'] = str(d['license_expiry']).split(' ')[0]
            if d.get('date_of_birth'):
                d['date_of_birth'] = str(d['date_of_birth']).split(' ')[0]
            result.append(d)


        return jsonify(result), 200

    except Exception as e:

        print(f"ERROR pending-verifications: {e}")

        try:
            get_db().rollback()
        except Exception:
            pass

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()


# ??? ADMIN USER MANAGEMENT ENDPOINTS ???????????????????????????????????????

def mask_email(email: str) -> str:
    """
    Data Privacy Act of 2012 (RA 10173) Dynamic Redaction.
    Automatically masks customer personal email addresses before delivering to API responses.
    Example: 'guamilsanchez@gmail.com' -> 'gu********ez@gmail.com'
    """
    if not email or '@' not in email:
        return email or ''
    if '*' in email:
        return email
    parts = email.split('@')
    user_part, domain_part = parts[0], parts[1]
    if len(user_part) <= 2:
        masked_user = user_part[0] + '*'
    elif len(user_part) <= 5:
        masked_user = user_part[0] + ('*' * (len(user_part) - 2)) + user_part[-1]
    else:
        masked_user = user_part[:2] + ('*' * max(3, len(user_part) - 4)) + user_part[-2:]
    return f"{masked_user}@{domain_part}"


@app.route('/admin/users/list', methods=['GET'])
@app.route('/api/admin/users/list', methods=['GET'])
def admin_users_list():
    """Full user list with all fields for admin management."""
    try:
        cur = get_cursor()
        cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify')")
        reg_settings = {s['key']: s['value'] for s in cur.fetchall()}
        min_bk = int(reg_settings.get('regular_customer_min_bookings', '3') or 3)
        auto_qual = reg_settings.get('regular_customer_auto_qualify', 'true').lower() == 'true'

        cur.execute("""
            SELECT u.id, u.full_name, u.email, u.phone, u.role, u.is_verified, u.is_frozen,
                   u.freeze_reason, u.loyalty_points, u.created_at,
                   u.profile_picture, u.auth_provider,
                   COALESCE(u.is_regular_customer, false) AS is_regular_customer,
                   COALESCE(u.regular_customer_manual, false) AS regular_customer_manual,
                   COALESCE(u.violation_strikes, 0) AS violation_strikes,
                   u.violation_last_at,
                   u.booking_suspension_until,
                   COALESCE(u.violation_commitment_fee_required, false) AS violation_commitment_fee_required,
                   COALESCE(u.violation_permanently_restricted, false) AS violation_permanently_restricted,
                   (SELECT COUNT(*) FROM bookings WHERE user_id = u.id AND LOWER(status) = 'completed') AS completed_bookings,
                   (SELECT COUNT(*) FROM bookings WHERE user_id = u.id) AS total_bookings,
                   (SELECT COALESCE(SUM(total_price), 0) FROM bookings WHERE user_id = u.id AND (LOWER(status) = 'completed' OR payment_status IN ('Paid', 'Fully Paid'))) AS total_spent
            FROM users u
            WHERE COALESCE(u.role, 'user') NOT IN ('admin', 'super_admin', 'superadmin', 'staff', 'consignor')
            ORDER BY u.created_at DESC
        """)
        users = cur.fetchall()
        result = []
        for u in users:
            d = dict(u)
            d['email'] = mask_email(d.get('email'))
            d['is_verified'] = int(d.get('is_verified') or 0)
            d['is_frozen'] = bool(d.get('is_frozen'))
            d['loyalty_points'] = int(d.get('loyalty_points') or 0)
            completed = int(d.get('completed_bookings') or 0)
            d['completed_bookings'] = completed
            d['total_bookings'] = int(d.get('total_bookings') or 0)
            d['total_spent'] = float(d.get('total_spent') or 0)
            d['auth_provider'] = d.get('auth_provider') or ''
            d['is_admin_registered'] = bool(d.get('auth_provider') == 'admin_walkin')
            
            is_reg = bool(d.get('regular_customer_manual')) or (auto_qual and completed >= min_bk)
            d['is_regular_customer'] = is_reg
            d['regular_customer_manual'] = bool(d.get('regular_customer_manual'))
            d['violation_strikes'] = int(d.get('violation_strikes') or 0)
            d['violation_commitment_fee_required'] = bool(d.get('violation_commitment_fee_required'))
            d['violation_permanently_restricted'] = bool(d.get('violation_permanently_restricted'))
            if d.get('violation_last_at'):
                d['violation_last_at'] = str(d['violation_last_at'])
            if d.get('booking_suspension_until'):
                d['booking_suspension_until'] = str(d['booking_suspension_until'])
            
            if d.get('created_at'):
                d['created_at'] = str(d['created_at'])
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>', methods=['GET'])
@app.route('/api/admin/users/<int:user_id>', methods=['GET'])
def admin_user_detail(user_id):
    """Get full user detail including booking count."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, full_name, email, phone, is_verified, is_frozen,
                   freeze_reason, loyalty_points, created_at,
                   profile_picture, auth_provider, province, municipality, barangay,
                   license_image_url, license_number, license_expiry, license_type,
                   COALESCE(is_regular_customer, false) AS is_regular_customer,
                   COALESCE(regular_customer_manual, false) AS regular_customer_manual,
                   COALESCE(violation_strikes, 0) AS violation_strikes,
                   violation_last_at,
                   booking_suspension_until,
                   COALESCE(violation_commitment_fee_required, false) AS violation_commitment_fee_required,
                   COALESCE(violation_permanently_restricted, false) AS violation_permanently_restricted
            FROM users WHERE id = %s
        """, (user_id,))
        user = cur.fetchone()
        if not user:
            return jsonify({"error": "User not found"}), 404
        d = dict(user)
        d['email'] = mask_email(d.get('email'))
        d['is_verified'] = int(d.get('is_verified') or 0)
        d['is_frozen'] = bool(d.get('is_frozen'))
        d['loyalty_points'] = int(d.get('loyalty_points') or 0)
        if d.get('created_at'):
            d['created_at'] = str(d['created_at'])
        if d.get('license_expiry'):
            d['license_expiry'] = str(d['license_expiry'])
        # Booking stats
        cur.execute("SELECT COUNT(*) as total FROM bookings WHERE user_id = %s", (user_id,))
        d['total_bookings'] = (cur.fetchone() or {}).get('total', 0)
        cur.execute("SELECT COUNT(*) as completed FROM bookings WHERE user_id = %s AND LOWER(status) = 'completed'", (user_id,))
        completed = (cur.fetchone() or {}).get('completed', 0)
        d['completed_bookings'] = completed
        cur.execute("SELECT COALESCE(SUM(total_price),0) as spent FROM bookings WHERE user_id = %s AND (LOWER(status) = 'completed' OR payment_status IN ('Paid', 'Fully Paid'))", (user_id,))
        d['total_spent'] = float((cur.fetchone() or {}).get('spent', 0))

        # Check qualification rule
        cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify')")
        reg_settings = {s['key']: s['value'] for s in cur.fetchall()}
        min_bk = int(reg_settings.get('regular_customer_min_bookings', '3') or 3)
        auto_qual = reg_settings.get('regular_customer_auto_qualify', 'true').lower() == 'true'

        is_reg = bool(d.get('regular_customer_manual')) or (auto_qual and completed >= min_bk)
        d['is_regular_customer'] = is_reg
        d['regular_customer_manual'] = bool(d.get('regular_customer_manual'))
        d['violation_strikes'] = int(d.get('violation_strikes') or 0)
        d['violation_commitment_fee_required'] = bool(d.get('violation_commitment_fee_required'))
        d['violation_permanently_restricted'] = bool(d.get('violation_permanently_restricted'))
        if d.get('violation_last_at'):
            d['violation_last_at'] = str(d['violation_last_at'])
        if d.get('booking_suspension_until'):
            d['booking_suspension_until'] = str(d['booking_suspension_until'])

        return jsonify(d), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>/toggle-regular-customer', methods=['POST'])
@app.route('/api/admin/users/<int:user_id>/toggle-regular-customer', methods=['POST'])
def admin_toggle_regular_customer(user_id):
    """Toggle or set manual regular customer status for a user."""
    data = request.get_json(silent=True) or {}
    try:
        cur = get_cursor()
        cur.execute("SELECT id, is_regular_customer, regular_customer_manual FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        if 'is_regular' in data:
            new_val = bool(data['is_regular'])
        else:
            new_val = not bool(user.get('regular_customer_manual'))
        
        cur.execute(
            "UPDATE users SET regular_customer_manual = %s, is_regular_customer = %s WHERE id = %s",
            (new_val, new_val, user_id)
        )
        commit_db()
        return jsonify({
            "message": f"User {'marked' if new_val else 'unmarked'} as Regular Customer.",
            "is_regular_customer": new_val,
            "regular_customer_manual": new_val
        }), 200
    except Exception as e:
        if 'cur' in locals():
            try: get_db().rollback()
            except Exception: pass
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/users/<int:user_id>/freeze', methods=['POST'])
@app.route('/api/admin/users/<int:user_id>/freeze', methods=['POST'])
def admin_freeze_user(user_id):
    """Freeze or unfreeze a user account."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    freeze = data.get('freeze', True)
    reason = (data.get('reason', '') or '').strip()[:200]
    try:
        cur = get_cursor()
        cur.execute(
            "UPDATE users SET is_frozen = %s, freeze_reason = %s WHERE id = %s",
            (freeze, reason if freeze else None, user_id)
        )
        commit_db()
        action = 'frozen' if freeze else 'unfrozen'
        return jsonify({"message": f"User account {action} successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>/violations', methods=['GET'])
@app.route('/api/admin/users/<int:user_id>/violations', methods=['GET'])
def admin_get_user_violations(user_id):
    """Get a user's violation history and current suspension status."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT violation_strikes, violation_last_at, booking_suspension_until,
                   violation_commitment_fee_required, violation_permanently_restricted
            FROM users WHERE id = %s
        """, (user_id,))
        urow = cur.fetchone()
        if not urow:
            return jsonify({'error': 'User not found'}), 404
        cur.execute("""
            SELECT h.id, h.booking_id, h.violation_number, h.suspension_type,
                   h.suspension_until, h.created_at, h.reset_at, h.reset_note,
                   a.full_name AS reset_by_name
            FROM user_violation_history h
            LEFT JOIN users a ON a.id = h.reset_by_admin_id
            WHERE h.user_id = %s
            ORDER BY h.created_at DESC
        """, (user_id,))
        history = []
        for row in (cur.fetchall() or []):
            r = dict(row)
            for k in ('suspension_until', 'created_at', 'reset_at'):
                if r.get(k): r[k] = str(r[k])
            history.append(r)
        d = dict(urow)
        if d.get('violation_last_at'): d['violation_last_at'] = str(d['violation_last_at'])
        if d.get('booking_suspension_until'): d['booking_suspension_until'] = str(d['booking_suspension_until'])
        d['violation_strikes'] = int(d.get('violation_strikes') or 0)
        d['history'] = history
        return jsonify(d), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/users/<int:user_id>/violations/reset', methods=['POST'])
@app.route('/api/admin/users/<int:user_id>/violations/reset', methods=['POST'])
def admin_reset_user_violations(user_id):
    """Reset a user's strikes and lift any suspension."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    note = str(data.get('note', '') or '').strip()[:250]
    admin_id = data.get('admin_id')
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None
    try:
        cur = get_cursor()
        cur.execute("""
            UPDATE users
            SET violation_strikes = 0,
                booking_suspension_until = NULL,
                violation_commitment_fee_required = FALSE,
                violation_permanently_restricted = FALSE,
                violation_last_at = NULL
            WHERE id = %s
        """, (user_id,))
        # Log the reset in history
        cur.execute("""
            UPDATE user_violation_history
            SET reset_by_admin_id = %s, reset_at = NOW(), reset_note = %s
            WHERE user_id = %s AND reset_at IS NULL
        """, (admin_id, note or 'Admin reset', user_id))
        commit_db()
        # Notify user
        try:
            from notifications import Notification_Service
            Notification_Service().notify_user(
                user_id,
                'Booking Restriction Lifted',
                'Your booking account has been restored by an admin. You can now book vehicles again.',
                'violation_reset'
            )
        except Exception:
            pass
        return jsonify({'message': 'Violations reset and suspension lifted successfully.'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/users/<int:user_id>/violations/blacklist', methods=['POST'])
@app.route('/api/admin/users/<int:user_id>/violations/blacklist', methods=['POST'])
def admin_blacklist_user(user_id):
    """Permanently restrict a user from booking."""
    data = request.get_json(silent=True) or {}
    blacklist = data.get('blacklist', True)
    try:
        cur = get_cursor()
        cur.execute("""
            UPDATE users
            SET violation_permanently_restricted = %s
            WHERE id = %s
        """, (blacklist, user_id))
        commit_db()
        action = 'permanently blacklisted' if blacklist else 'removed from blacklist'
        try:
            from notifications import Notification_Service
            if blacklist:
                Notification_Service().notify_user(
                    user_id,
                    'Account Booking Restriction',
                    'Your account has been permanently restricted from making bookings due to repeated violations. Contact support for assistance.',
                    'violation_blacklist'
                )
        except Exception:
            pass
        return jsonify({'message': f'User {action} successfully.'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/users/<int:user_id>/violations/edit', methods=['POST', 'PUT'])
@app.route('/api/admin/users/<int:user_id>/violations/edit', methods=['POST', 'PUT'])
def admin_edit_user_violations(user_id):
    """
    Admin manually updates a user's account standing:
    - violation_strikes (int)
    - booking_suspension_until (ISO string, datetime, or null)
    - violation_permanently_restricted (bool)
    - violation_commitment_fee_required (bool)
    - admin_id (int)
    - note (str)
    """
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    strikes = data.get('violation_strikes')
    susp_until = data.get('booking_suspension_until')
    perm = data.get('violation_permanently_restricted')
    fee_req = data.get('violation_commitment_fee_required')
    note = (data.get('note') or '').strip()[:200]
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, violation_strikes FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        if not user:
            return jsonify({'error': 'User not found'}), 404

        susp_dt = None
        if susp_until:
            from datetime import datetime, timezone
            try:
                clean_s = str(susp_until).replace('Z', '+00:00')
                if 'T' in clean_s:
                    susp_dt = datetime.fromisoformat(clean_s)
                else:
                    susp_dt = datetime.strptime(clean_s, '%Y-%m-%d %H:%M:%S')
                if susp_dt.tzinfo is None:
                    susp_dt = susp_dt.replace(tzinfo=timezone.utc)
            except Exception as _ex:
                print(f"[ViolationEdit] Date parse warning: {_ex}")
                susp_dt = None

        strikes_int = int(strikes) if strikes is not None else int(user.get('violation_strikes') or 0)
        perm_bool = bool(perm) if perm is not None else False
        fee_bool = bool(fee_req) if fee_req is not None else False

        if strikes_int == 0 and not perm_bool and not susp_dt:
            cur.execute("""
                UPDATE users
                SET violation_strikes = 0,
                    booking_suspension_until = NULL,
                    violation_permanently_restricted = FALSE,
                    violation_commitment_fee_required = %s,
                    violation_last_at = NULL
                WHERE id = %s
            """, (fee_bool, user_id))
        else:
            cur.execute("""
                UPDATE users
                SET violation_strikes = %s,
                    booking_suspension_until = %s,
                    violation_permanently_restricted = %s,
                    violation_commitment_fee_required = %s,
                    violation_last_at = CASE WHEN violation_last_at IS NULL THEN NOW() ELSE violation_last_at END
                WHERE id = %s
            """, (strikes_int, susp_dt, perm_bool, fee_bool, user_id))

        action_desc = f"Admin set {strikes_int} strike(s)"
        if perm_bool: action_desc += " [Permanent Restriction]"
        elif susp_dt: action_desc += f" [Suspended until {susp_dt.strftime('%Y-%m-%d %H:%M')}]"

        cur.execute("""
            INSERT INTO user_violation_history
                (user_id, violation_number, suspension_type, suspension_until,
                 reset_by_admin_id, reset_at, reset_note)
            VALUES (%s, %s, %s, %s, %s, NOW(), %s)
        """, (user_id, strikes_int, action_desc, susp_dt, admin_id, note or 'Manual admin update'))

        commit_db()

        try:
            from notifications import Notification_Service
            ns = Notification_Service()
            if perm_bool:
                msg = f"Your account booking status has been updated: Permanent Booking Restriction. Note: {note}" if note else "Your account booking status has been updated: Permanent Booking Restriction."
                ns.notify_user(user_id, "Account Standing Updated", msg, "violation_update")
            elif susp_dt:
                msg = f"Your booking suspension has been updated until {susp_dt.strftime('%B %d, %Y %I:%M %p')}. Note: {note}" if note else f"Your booking suspension has been updated until {susp_dt.strftime('%B %d, %Y %I:%M %p')}."
                ns.notify_user(user_id, "Account Standing Updated", msg, "violation_update")
            else:
                msg = f"Your account standing has been updated by an administrator. Active strikes: {strikes_int}. Note: {note}" if note else f"Your account standing has been updated by an administrator. Active strikes: {strikes_int}."
                ns.notify_user(user_id, "Account Standing Updated", msg, "violation_update")
        except Exception:
            pass

        return jsonify({'message': 'Account standing updated successfully.'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/violations', methods=['GET'])
@app.route('/api/admin/violations', methods=['GET'])
def admin_list_violations():
    """List all users with any violations (strikes > 0 or suspended)."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, full_name, email, phone,
                   violation_strikes, violation_last_at, booking_suspension_until,
                   violation_commitment_fee_required, violation_permanently_restricted,
                   is_frozen
            FROM users
            WHERE violation_strikes > 0
               OR booking_suspension_until IS NOT NULL
               OR violation_permanently_restricted = TRUE
            ORDER BY violation_strikes DESC, violation_last_at DESC
        """)
        users = []
        for row in (cur.fetchall() or []):
            r = dict(row)
            if r.get('violation_last_at'): r['violation_last_at'] = str(r['violation_last_at'])
            if r.get('booking_suspension_until'): r['booking_suspension_until'] = str(r['booking_suspension_until'])
            r['violation_strikes'] = int(r.get('violation_strikes') or 0)
            users.append(r)
        return jsonify({'users': users, 'total': len(users)}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/violation-settings', methods=['GET'])
@app.route('/api/admin/violation-settings', methods=['GET'])
def admin_get_violation_settings():
    """Get all violation system configuration settings."""
    try:
        cur = get_cursor()
        keys = [
            'violation_max_strikes', 'violation_1st_suspension_hours',
            'violation_2nd_suspension_days', 'violation_commitment_fee_amount',
            'violation_auto_reset_clean_days', 'violation_warning_15min_enabled',
            'violation_warning_5min_enabled'
        ]
        cur.execute("SELECT key, value FROM settings WHERE key = ANY(%s)", (keys,))
        result = {row['key']: row['value'] for row in (cur.fetchall() or [])}
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/violation-settings', methods=['POST'])
@app.route('/api/admin/violation-settings', methods=['POST'])
def admin_save_violation_settings():
    """Update violation system configuration settings."""
    data = request.get_json(silent=True) or {}
    allowed_keys = [
        'violation_max_strikes', 'violation_1st_suspension_hours',
        'violation_2nd_suspension_days', 'violation_commitment_fee_amount',
        'violation_auto_reset_clean_days', 'violation_warning_15min_enabled',
        'violation_warning_5min_enabled'
    ]
    try:
        cur = get_cursor()
        v_bounds = {
            'violation_max_strikes': (1, 10, int),
            'violation_1st_suspension_hours': (1, 168, int),
            'violation_2nd_suspension_days': (1, 60, int),
            'violation_commitment_fee_amount': (0, 5000, int),
            'violation_auto_reset_clean_days': (1, 365, int),
        }
        for key in allowed_keys:
            if key in data:
                val = data[key]
                if key in v_bounds:
                    min_val, max_val, cast_type = v_bounds[key]
                    try:
                        num_v = cast_type(float(val))
                        if num_v < min_val: num_v = min_val
                        elif num_v > max_val: num_v = max_val
                        val = str(num_v)
                    except (ValueError, TypeError):
                        continue
                elif key in ['violation_warning_15min_enabled', 'violation_warning_5min_enabled']:
                    val = 'true' if str(val).lower() in ['true', '1', 'yes'] else 'false'
                cur.execute("""
                    INSERT INTO settings (key, value) VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, (key, str(val)))
        commit_db()
        return jsonify({'message': 'Violation settings saved.'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/violation-status', methods=['GET'])
@app.route('/api/user/violation-status', methods=['GET'])
def user_violation_status():
    """Customer checks their own violation/suspension status."""
    user_id = request.args.get('user_id', type=int)
    if not user_id:
        return jsonify({'error': 'user_id required'}), 400
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT violation_strikes, violation_last_at, booking_suspension_until,
                   violation_commitment_fee_required, violation_permanently_restricted
            FROM users WHERE id = %s
        """, (user_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'User not found'}), 404
        d = dict(row)
        if d.get('violation_last_at'): d['violation_last_at'] = str(d['violation_last_at'])
        if d.get('booking_suspension_until'): d['booking_suspension_until'] = str(d['booking_suspension_until'])
        d['violation_strikes'] = int(d.get('violation_strikes') or 0)
        # Compute is_currently_suspended
        sus_until = row.get('booking_suspension_until')
        perm = bool(row.get('violation_permanently_restricted'))
        if perm:
            d['is_suspended'] = True
            d['suspension_type'] = 'permanent'
        elif sus_until:
            from datetime import timezone as _tz
            import datetime as _dt_mod
            now_utc = _dt_mod.datetime.now(_tz.utc)
            if sus_until.tzinfo is None:
                sus_until = sus_until.replace(tzinfo=_tz.utc)
            d['is_suspended'] = now_utc < sus_until
            d['suspension_type'] = 'temporary' if d['is_suspended'] else 'none'
        else:
            d['is_suspended'] = False
            d['suspension_type'] = 'none'

        # Fetch violation history
        cur.execute("""
            SELECT h.id, h.booking_id, h.violation_number, h.suspension_type,
                   h.suspension_until, h.created_at, h.reset_at, h.reset_note
            FROM user_violation_history h
            WHERE h.user_id = %s
            ORDER BY h.created_at DESC
        """, (user_id,))
        history = []
        for hrow in (cur.fetchall() or []):
            hr = dict(hrow)
            for k in ('suspension_until', 'created_at', 'reset_at'):
                if hr.get(k): hr[k] = str(hr[k])
            history.append(hr)
        d['history'] = history

        return jsonify(d), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/user/booking-eligibility', methods=['GET'])
@app.route('/api/user/booking-eligibility', methods=['GET'])
def user_booking_eligibility():
    """
    Checks if a user is eligible to book a vehicle before opening the booking form.
    Returns HTTP 200 with details so frontend can display the appropriate modal
    without logging red 4xx network errors in DevTools console.
    """
    user_id = request.args.get('user_id', type=int)
    if not user_id:
        return jsonify({'eligible': False, 'error': 'user_id required', 'message': 'Please log in to continue.'}), 200
    try:
        cur = get_cursor()

        # 1. Check for outstanding balance / unpaid penalty
        cur.execute("""
            SELECT id, total_price, balance_amount, penalty_amount
            FROM bookings
            WHERE user_id = %s
              AND balance_amount > 0
              AND status NOT IN ('Cancelled', 'Rejected')
              AND payment_status NOT IN ('Refund Pending', 'Refunded', 'Cancelled')
            ORDER BY id DESC LIMIT 1
        """, (user_id,))
        unpaid_bk = cur.fetchone()
        if unpaid_bk:
            cur.execute("SELECT value FROM settings WHERE key = 'block_booking_on_unpaid_penalty'")
            setting_row = cur.fetchone()
            block_enabled = (setting_row.get('value', 'true').lower() in ('true', '1', 'yes')) if setting_row else True
            if block_enabled:
                u_bid = unpaid_bk.get('id') or unpaid_bk.get('booking_id')
                u_bal = float(unpaid_bk.get('balance_amount') or 0)
                return jsonify({
                    'eligible': False,
                    'reason': 'unpaid_balance',
                    'has_unpaid_balance': True,
                    'unpaid_booking_id': u_bid,
                    'balance_amount': u_bal,
                    'error': 'Outstanding Balance Required',
                    'message': f"You have an outstanding balance / unpaid penalty of PHP {u_bal:,.2f} on Booking #{u_bid}. Please settle your balance before booking another vehicle."
                }), 200

        # 2. Check for violation suspensions or permanent restriction
        cur.execute("""
            SELECT violation_strikes, booking_suspension_until,
                   violation_permanently_restricted, violation_commitment_fee_required
            FROM users WHERE id = %s
        """, (user_id,))
        vrow = cur.fetchone()
        if vrow:
            perm = bool(vrow.get('violation_permanently_restricted'))
            sus_until = vrow.get('booking_suspension_until')
            if perm:
                return jsonify({
                    'eligible': False,
                    'reason': 'permanently_restricted',
                    'suspended': True,
                    'suspension_type': 'permanent',
                    'error': 'Account Restricted',
                    'message': 'Your account has been permanently restricted from booking due to repeated payment violations. Please contact support.'
                }), 200
            if sus_until:
                from datetime import timezone as _tz
                import datetime as _dt_mod
                now_utc = _dt_mod.datetime.now(_tz.utc)
                if sus_until.tzinfo is None:
                    sus_until = sus_until.replace(tzinfo=_tz.utc)
                if now_utc < sus_until:
                    return jsonify({
                        'eligible': False,
                        'reason': 'temporary_suspension',
                        'suspended': True,
                        'suspension_type': 'temporary',
                        'suspension_until': sus_until.isoformat(),
                        'error': 'Account Suspended',
                        'message': f'Your account is temporarily suspended from booking until {sus_until.strftime("%B %d, %Y %I:%M %p")} UTC due to unpaid booking violations.'
                    }), 200
                else:
                    cur.execute("UPDATE users SET booking_suspension_until = NULL WHERE id = %s", (user_id,))

        # 3. Check for active ongoing booking (1 active booking rule)
        cur.execute("""
            SELECT id, status FROM bookings
            WHERE user_id = %s
              AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
            LIMIT 1
        """, (user_id,))
        active_bk = cur.fetchone()
        if active_bk:
            return jsonify({
                'eligible': False,
                'reason': 'active_booking',
                'active_booking_id': active_bk.get('id'),
                'error': 'Active Booking Exists',
                'message': 'You already have an active booking. Please complete or cancel it first.'
            }), 200

        # All checks passed
        return jsonify({
            'eligible': True,
            'message': 'Eligible to book'
        }), 200
    except Exception as e:
        return jsonify({'eligible': True, 'warning': str(e)}), 200
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/users/<int:user_id>/edit', methods=['PUT'])
@app.route('/api/admin/users/<int:user_id>/edit', methods=['PUT'])
def admin_edit_user(user_id):
    """Edit user basic info."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    first_name = (data.get('first_name', '') or '').strip()[:30]
    middle_name = (data.get('middle_name', '') or '').strip()[:30]
    last_name = (data.get('last_name', '') or '').strip()[:30]
    phone = (data.get('phone', '') or '').strip()[:11]
    if not first_name or not last_name:
        return jsonify({"error": "First name and last name are required"}), 400
    try:
        cur = get_cursor()
        cur.execute(
            "UPDATE users SET first_name = %s, middle_name = %s, last_name = %s, phone = %s WHERE id = %s",
            (first_name, middle_name or None, last_name, phone or None, user_id)
        )
        commit_db()
        return jsonify({"message": "User updated successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>/loyalty', methods=['PUT'])
@app.route('/api/admin/users/<int:user_id>/loyalty', methods=['PUT'])
def admin_set_loyalty(user_id):
    """Set loyalty points for a user."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    points = data.get('points')
    if points is None:
        return jsonify({"error": "Valid points value required"}), 400
    try:
        points_val = max(0, min(100000, int(points)))
    except (ValueError, TypeError):
        return jsonify({"error": "Valid points value required"}), 400
    try:
        cur = get_cursor()
        cur.execute("UPDATE users SET loyalty_points = %s WHERE id = %s", (points_val, user_id))
        commit_db()
        return jsonify({"message": f"Loyalty points set to {points}."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>/reset-password', methods=['POST'])
@app.route('/api/admin/users/<int:user_id>/reset-password', methods=['POST'])
def admin_reset_password(user_id):
    """Reset user password to a new value."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or {}
    new_password = (data.get('new_password', '') or '').strip()
    if len(new_password) < 8 or len(new_password) > 64:
        return jsonify({"error": "Password must be between 8 and 64 characters"}), 400
    hashed = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
    try:
        cur = get_cursor()
        cur.execute("UPDATE users SET password = %s WHERE id = %s", (hashed, user_id))
        commit_db()
        return jsonify({"message": "Password reset successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/<int:user_id>', methods=['DELETE'])
@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
def admin_delete_user(user_id):
    """Permanently delete a user account."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (user_id,))
        target = cur.fetchone()
        if not target:
            return jsonify({"error": "User not found"}), 404
        if (target.get('role') or '').lower().replace(' ', '_') in ('super_admin', 'superadmin'):
            return jsonify({"error": "Super Admin accounts cannot be deleted."}), 403

        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        commit_db()
        return jsonify({"message": "User deleted successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/users/export', methods=['GET'])
@app.route('/api/admin/users/export', methods=['GET'])
def admin_export_users():
    """Export users as CSV."""
    import csv, io
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, full_name, email, phone, is_verified, is_frozen,
                   loyalty_points, created_at
            FROM users 
            WHERE COALESCE(role, 'user') NOT IN ('admin', 'super_admin', 'superadmin', 'staff', 'consignor')
            ORDER BY created_at DESC
        """)
        users = cur.fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['ID', 'Full Name', 'Email', 'Phone', 'Verified', 'Frozen', 'Loyalty Points', 'Joined'])
        for u in users:
            d = dict(u)
            writer.writerow([
                d['id'], d['full_name'], d['email'], d.get('phone', ''),
                'Yes' if d.get('is_verified') else 'No',
                'Yes' if d.get('is_frozen') else 'No',
                d.get('loyalty_points', 0),
                str(d.get('created_at', ''))
            ])
        from flask import Response
        return Response(
            output.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=users_export.csv'}
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ??? END ADMIN USER MANAGEMENT ??????????????????????????????????????????????



@app.route('/user/points', methods=['GET'])
@app.route('/api/user/points', methods=['GET'])
def get_user_points():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "User ID required"}), 400
    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("SELECT loyalty_points FROM users WHERE id = %s", (user_id,))

        user = cur.fetchone()

        return jsonify({"points": user['loyalty_points'] if user else 0}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()




@app.route('/auth/resend-otp', methods=['POST'])
@app.route('/api/auth/resend-otp', methods=['POST'])
def resend_otp():
    """Resend a new 6-digit OTP to the user's email."""
    try:
        data = request.json or {}
        email = (data.get('email') or '').strip().lower()
        if not email:
            return jsonify({"error": "Email is required"}), 400
        
        import random
        otp = str(random.randint(100000, 999999))
        save_email_otp(email, otp)
        
        send_verification_email(email, otp)
        return jsonify({"message": "Verification code sent!"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/auth/verify-email', methods=['POST'])
@app.route('/api/auth/verify-email', methods=['POST'])
def verify_email():
    """Verify the 6-digit OTP sent to the user's gmail."""
    data = request.json or {}
    email = (data.get('email') or '').strip().lower()
    otp = str(data.get('otp') or '').strip()

    if not email or not otp:
        return jsonify({"error": "Email and OTP are required"}), 400

    if len(email) > 60:
        return jsonify({"error": "Email cannot exceed 60 characters"}), 400

    if len(otp) != 6 or not otp.isdigit():
        return jsonify({"error": "OTP must be exactly 6 digits"}), 400

    if verify_email_otp(email, otp):
        try:
            cur = get_cursor()
            cur.execute("""
                UPDATE users 
                SET is_email_verified = True, force_logout_at = NULL 
                WHERE LOWER(TRIM(email)) = %s 
                RETURNING id, full_name, is_driver, is_verified
            """, (email,))
            user = cur.fetchone()
            commit_db()

            if user:
                return jsonify({
                    "message": "Email verified successfully!",
                    "user": {
                        "id": user['id'],
                        "fullName": user['full_name'],
                        "isVerified": user['is_verified'] if user['is_verified'] is not None else 0
                    }
                }), 200
            else:
                return jsonify({"message": "Email verified successfully!"}), 200

        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        return jsonify({"error": "Invalid or expired verification code"}), 400



@app.route('/auth/google', methods=['POST'])
@app.route('/api/auth/google', methods=['POST'])
def google_auth():

    data = request.json

    print(f"[GOOGLE_AUTH] Received data keys: {list(data.keys()) if data else 'None'}")

    print(f"[GOOGLE_AUTH] credential: {data.get('credential')[:50] if data and data.get('credential') else 'None'}...")

    print(f"[GOOGLE_AUTH] id_token: {data.get('id_token')[:50] if data and data.get('id_token') else 'None'}...")

    

    # Accept both 'credential' and 'id_token' for compatibility

    credential = data.get('credential') or data.get('id_token')

    is_driver = 1 if data.get('is_driver') else 0

    email = data.get('email')

    name = data.get('name')

    

    if not credential:

        print(f"[GOOGLE_AUTH] ERROR: No credential found! Data: {data}")

        return jsonify({"error": "No credential provided"}), 400



    try:

        # Decode the token without verification to see what's in it

        import base64

        import json

        

        # Split the JWT token (format: header.payload.signature)

        parts = credential.split('.')

        if len(parts) != 3:

            # Not a JWT - could be an OAuth2 access token from web flow.
            # In this case, email and name must be provided directly by the frontend
            # (which already verified them via Google's userinfo endpoint).
            if email and '@' in email:
                print(f"[GOOGLE_AUTH] Access token flow - using provided email: {email}")
                idinfo = {
                    'email': email,
                    'name': name or 'Google User',
                    'sub': 'oauth2_' + email.replace('@', '_').replace('.', '_'),
                    'email_verified': True
                }
            else:
                print(f"[GOOGLE_AUTH] Invalid token format and no email provided")
                return jsonify({"error": "Invalid token format"}), 401

        else:

            # Decode the payload (add padding if needed)

            payload = parts[1]

            padding = 4 - len(payload) % 4

            if padding != 4:

                payload += '=' * padding

            

            decoded = base64.urlsafe_b64decode(payload)

            idinfo = json.loads(decoded)

            

            print(f"[GOOGLE_AUTH] Decoded token - email: {idinfo.get('email')}, aud: {idinfo.get('aud')}, azp: {idinfo.get('azp')}")

            

            # For now, trust the token if it has required fields

            if not idinfo.get('email') or not idinfo.get('sub'):

                print(f"[GOOGLE_AUTH] Token missing required fields")

                return jsonify({"error": "Invalid token - missing fields"}), 401



        # ID token is valid. Get the user's Google ID (sub), email, and name.
        email = idinfo['email']

        name = idinfo.get('name', 'Google User')

        google_id = idinfo['sub']

        google_email_verified = idinfo.get('email_verified', False)

        # Use a fresh direct connection to avoid g.db_conn aborted-transaction cascade
        import psycopg as _psycopg_ga
        from config import SUPABASE_DB_URL as _GA_DB_URL
        from psycopg.rows import dict_row as _dict_row_ga

        _ga_conn = _psycopg_ga.connect(conninfo=_GA_DB_URL, row_factory=_dict_row_ga)
        try:
            with _ga_conn.cursor() as _gc:
                # 1. Find the user
                _gc.execute("SELECT id, full_name, email FROM users WHERE email = %s", (email,))
                user = _gc.fetchone()

                if user:
                    # 2a. User exists — try to update google_id / auth_provider / force_logout_at
                    try:
                        _gc.execute(
                            "UPDATE users SET google_id = %s, auth_provider = 'google', force_logout_at = NULL WHERE email = %s",
                            (google_id, email)
                        )
                        _ga_conn.commit()
                        print(f"[GOOGLE_AUTH] Updated existing user google_id for {email}")
                    except Exception as _ue:
                        _ga_conn.rollback()
                        print(f"[GOOGLE_AUTH] UPDATE google_id failed (non-fatal): {_ue}")

                    # 3. Re-fetch fresh user data
                    try:
                        _gc.execute(
                            "SELECT id, full_name, role, is_email_verified, is_driver, is_verified, loyalty_points FROM users WHERE email = %s",
                            (email,)
                        )
                        user_fresh = _gc.fetchone() or {}
                    except Exception as _rfe:
                        _ga_conn.rollback()
                        print(f"[GOOGLE_AUTH] Re-fetch failed: {_rfe}")
                        # Fallback: use what we know
                        user_fresh = {'id': user['id'], 'full_name': user['full_name']}

                    user_id    = user_fresh.get('id') or user['id']
                    full_name  = user_fresh.get('full_name') or user['full_name']
                    is_drv     = int(user_fresh.get('is_driver') or 0)
                    is_ver     = int(user_fresh.get('is_verified') or 0)
                    lp         = int(user_fresh.get('loyalty_points') or 0)
                    email_ver  = bool(user_fresh.get('is_email_verified') or google_email_verified)
                    user_role  = (user_fresh.get('role') or 'customer').lower()
                    if user_role in ['consignor', 'admin', 'super_admin', 'superadmin', 'staff']:
                        portal_name = "Consignor Portal" if user_role == 'consignor' else "Admin Portal"
                        return jsonify({
                            "error": "Staff/Partner Account",
                            "message": f"This email is registered as an official {user_role.replace('_', ' ').title()} account. Please log in through the {portal_name}."
                        }), 403

                    # 4. If Google says email is verified, mark it in DB
                    if google_email_verified and not user_fresh.get('is_email_verified'):
                        try:
                            _gc.execute("UPDATE users SET is_email_verified = TRUE WHERE email = %s", (email,))
                            _ga_conn.commit()
                        except Exception as _eve:
                            _ga_conn.rollback()
                            print(f"[GOOGLE_AUTH] Mark email_verified failed (non-fatal): {_eve}")

                    # Google emails are always verified — skip OTP
                    return jsonify({
                        "message": "login success",
                        "user": {
                            "id": user_id,
                            "fullName": full_name,
                            "email": email,
                            "isDriver": is_drv,
                            "isVerified": is_ver,
                            "loyaltyPoints": lp
                        },
                        "verification_required": False
                    }), 200

                else:
                    # 2b. New user — insert (split Google name into first/last)
                    _name_parts = (name or '').strip().split(' ', 1)
                    _first = _name_parts[0] if _name_parts else name
                    _last = _name_parts[1] if len(_name_parts) > 1 else ''
                    try:
                        _gc.execute(
                            "INSERT INTO users (first_name, last_name, email, google_id, auth_provider, is_driver, is_email_verified, is_verified) VALUES (%s, %s, %s, %s, 'google', %s, %s, 0) RETURNING id",
                            (_first, _last, email, google_id, is_driver, google_email_verified)
                        )
                        new_row = _gc.fetchone()
                        new_user_id = new_row['id'] if new_row else None
                        _ga_conn.commit()
                    except Exception as _ie:
                        _ga_conn.rollback()
                        # Insert might fail if google_id/auth_provider columns don't exist yet
                        print(f"[GOOGLE_AUTH] INSERT with google columns failed: {_ie}, trying basic insert")
                        _gc.execute(
                            "INSERT INTO users (first_name, last_name, email, is_driver, is_email_verified, is_verified) VALUES (%s, %s, %s, %s, %s, 0) RETURNING id",
                            (_first, _last, email, is_driver, google_email_verified)
                        )
                        new_row = _gc.fetchone()
                        new_user_id = new_row['id'] if new_row else None
                        _ga_conn.commit()

                    return jsonify({
                        "message": "login success",
                        "user": {
                            "id": new_user_id,
                            "fullName": name,
                            "email": email,
                            "isDriver": is_driver,
                            "isVerified": 0,
                            "loyaltyPoints": 0
                        },
                        "verification_required": False
                    }), 201

        finally:
            _ga_conn.close()



    except ValueError:

        # Invalid token

        return jsonify({"error": "Invalid Google token"}), 401

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500




@app.route('/users/<int:user_id>/fcm-token', methods=['POST'])
@app.route('/api/users/<int:user_id>/fcm-token', methods=['POST'])
def register_fcm_token(user_id):
    """Register or update FCM token for push notifications"""
    try:
        data = request.get_json() or {}
        fcm_token = data.get('fcm_token', '').strip()
        
        if not fcm_token:
            return jsonify({"error": "fcm_token is required"}), 400
            
        cur = get_cursor()
        
        # Clear this token from any OTHER user so only this active user has it
        cur.execute(
            "UPDATE users SET fcm_token = NULL WHERE fcm_token = %s AND id != %s",
            (fcm_token, user_id)
        )
        # Update user's FCM token
        cur.execute(
            "UPDATE users SET fcm_token = %s WHERE id = %s",
            (fcm_token, user_id)
        )
        commit_db()
        
        return jsonify({
            "message": "FCM token registered successfully",
            "user_id": user_id
        }), 200
        
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/test-fcm-config', methods=['GET'])
@app.route('/api/test-fcm-config', methods=['GET'])
def test_fcm_config():
    """Test FCM configuration and show detailed status"""
    try:
        from config import FCM_SERVER_KEY
        import os
        
        # Check configuration
        server_key = os.environ.get('FCM_SERVER_KEY', FCM_SERVER_KEY)
        
        config_status = {
            'fcm_server_key_configured': bool(server_key and server_key.strip() != ''),
            'fcm_server_key_length': len(server_key) if server_key else 0,
            'fcm_server_key_preview': f"{server_key[:10]}...{server_key[-10:]}" if server_key and len(server_key) > 20 else server_key,
            'environment_fcm_key': bool(os.environ.get('FCM_SERVER_KEY')),
        }
        
        # Test FCM service
        try:
            from notifications import fcm_service
            # Try to get access token (V1 API test)
            try:
                access_token = fcm_service._get_access_token()
                config_status['fcm_v1_api_token'] = bool(access_token)
            except Exception as v1_err:
                config_status['fcm_v1_api_error'] = str(v1_err)
                config_status['fcm_v1_api_token'] = False
        except Exception as fcm_err:
            config_status['fcm_service_error'] = str(fcm_err)
        
        return jsonify({
            'status': 'success',
            'config': config_status,
            'message': 'FCM configuration test completed'
        }), 200
        
    except Exception as e:
        return jsonify({
            'status': 'error',
            'error': str(e)
        }), 500


@app.route('/test-push/<int:user_id>', methods=['POST'])
@app.route('/api/test-push/<int:user_id>', methods=['POST'])
def test_push_notification(user_id):
    """Test endpoint to send push notification to a user"""
    try:
        data = request.get_json() or {}
        title = data.get('title', 'Test Notification')
        message = data.get('message', 'This is a test push notification from Autoride')
        
        # Send both in-app and push notification
        from notifications import notification_service
        success = notification_service.notify_user(
            user_id,
            title,
            message,
            'test_notification'
        )
        
        if success:
            return jsonify({
                "message": "Test notification sent successfully",
                "user_id": user_id
            }), 200
        else:
            return jsonify({"error": "Failed to send notification"}), 500
            
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route('/admin/send-custom-push', methods=['POST'])
@app.route('/api/admin/send-custom-push', methods=['POST'])
def admin_send_custom_push():
    """Admin endpoint to send custom push notification or broadcast to all users"""
    try:
        data = request.get_json() or {}
        title = (data.get('title', '') or '').strip()[:80]
        body = (data.get('body', '') or '').strip()[:500]
        user_id = data.get('user_id')
        broadcast = data.get('broadcast', False)
        
        if not title or not body:
            return jsonify({"error": "Title and body are required"}), 400
            
        from notifications import notification_service
        
        if broadcast:
            # Send to all users using the existing database cursor/transaction
            cur = get_cursor()
            cur.execute("SELECT id, fcm_token FROM users")
            users = cur.fetchall()
            
            success_count = 0
            # 1. Bulk insert in-app notifications
            for u in users:
                try:
                    cur.execute(
                        """
                        INSERT INTO notifications (user_id, admin_id, title, message, type)
                        VALUES (%s, NULL, %s, %s, %s)
                        """,
                        (u['id'], title, body, 'admin_broadcast')
                    )
                    success_count += 1
                except Exception as e:
                    print(f"Failed to insert in-app notification for user {u['id']}: {e}")
            
            # Commit the changes to the database
            commit_db()
            
            # 2. Dispatch FCM push notifications for users who have tokens
            try:
                from notifications import fcm_service
                for u in users:
                    token = u.get('fcm_token')
                    if token:
                        try:
                            fcm_service.send_push(token, title, body, channel_id='autoride_customer_high_priority')
                        except Exception as push_err:
                            print(f"FCM push failed for user {u['id']}: {push_err}")
            except Exception as fcm_err:
                print(f"FCM service error: {fcm_err}")
                
            return jsonify({
                "message": f"Broadcast push notification sent successfully to {success_count} users."
            }), 200
        else:
            if not user_id:
                return jsonify({"error": "User ID is required for sending individual notification"}), 400
                
            ok = notification_service.notify_user(
                int(user_id),
                title,
                body,
                'admin_custom_push'
            )
            if ok:
                return jsonify({"message": "Push notification sent successfully"}), 200
            else:
                return jsonify({"error": "Failed to send notification. User might not have a registered device/token."}), 500
                
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500



@app.route('/admin/upload-refund-proof', methods=['POST'])
@app.route('/api/admin/upload-refund-proof', methods=['POST'])
def upload_refund_proof():

    booking_id = request.form.get('booking_id')

    admin_id = request.form.get('admin_id')

    

    if not booking_id or not admin_id:

        return jsonify({"error": "Booking ID and Admin ID are required"}), 400



    if 'proof' not in request.files:

        return jsonify({"error": "No proof file uploaded"}), 400

        

    file = request.files['proof']

    if file.filename == '':

        return jsonify({"error": "No selected file"}), 400

    _img_err = reject_non_image(file, "Refund proof", allow_pdf=True)
    if _img_err:
        return _img_err

    try:

        cur = get_cursor()

        

        # Ensure column exists

        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_proof_url TEXT")

        

        filename = secure_filename(f"refund_{booking_id}_{int(datetime.now().timestamp())}_{file.filename}")

        # Read file bytes
        file_bytes = file.read()
        url = None  # Will only be set if Supabase upload succeeds

        # Upload to persistent storage (Local VPS Storage or Supabase fallback)
        try:
            if USE_LOCAL_STORAGE:
                supabase.storage.from_('refund-proofs').upload(
                    path=filename,
                    file=file_bytes,
                    file_options={"content-type": file.content_type or "image/jpeg", "upsert": "true"}
                )
                url = supabase.storage.from_('refund-proofs').get_public_url(filename)
            else:
                import urllib.request as _urlreq
                import json as _json
                from config import SUPABASE_URL, SUPABASE_SERVICE_KEY
                _auth_headers = {
                    'Authorization': f'Bearer {SUPABASE_SERVICE_KEY}',
                    'apikey': SUPABASE_SERVICE_KEY
                }
                _bucket_data = _json.dumps({'id': 'refund-proofs', 'name': 'refund-proofs', 'public': True}).encode()
                _bucket_req = _urlreq.Request(
                    f"{SUPABASE_URL}/storage/v1/bucket",
                    data=_bucket_data,
                    headers={**_auth_headers, 'Content-Type': 'application/json'},
                    method='POST'
                )
                try: _urlreq.urlopen(_bucket_req, timeout=5)
                except Exception: pass
                supa_path = f"refund-proofs/{filename}"
                _upload_req = _urlreq.Request(
                    f"{SUPABASE_URL}/storage/v1/object/{supa_path}",
                    data=file_bytes,
                    headers={**_auth_headers, 'Content-Type': file.content_type or 'image/jpeg', 'x-upsert': 'true'},
                    method='POST'
                )
                with _urlreq.urlopen(_upload_req, timeout=15) as _resp:
                    if _resp.status in (200, 201):
                        url = f"{SUPABASE_URL}/storage/v1/object/public/refund-proofs/{filename}"
        except Exception as _supa_err:
            print(f"Storage upload failed: {_supa_err}")
            return jsonify({"error": "Failed to upload proof image. Please try again."}), 500

        if not url:
            return jsonify({"error": "Failed to upload proof image to storage. Please try again."}), 500

        ref_val = request.form.get('refund_ref', '').strip()
        cur.execute("""

            UPDATE bookings 

            SET payment_status = 'Refunded', 

                refund_proof_url = %s,
                refunded_at = NOW(),
                refund_ref = CASE WHEN %s != '' THEN %s ELSE refund_ref END

            WHERE id = %s

        """, (url, ref_val, ref_val, booking_id))
        commit_db()  # Commit immediately after the status update

        # Notify customer
        try:
            cur2 = get_cursor()
            cur2.execute('SELECT user_id, refund_amount FROM bookings WHERE id = %s', (booking_id,))
            bk = cur2.fetchone()
            if bk and bk['user_id']:
                notification_service.notify_user(
                    bk['user_id'],
                    'Refund Processed',
                    f"Your refund of PHP {float(bk['refund_amount'] or 0):,.2f} for Booking #{booking_id} has been sent. Please check your account.",
                    'refund_processed'
                )
            cur2.close()
        except Exception:
            pass

        # Log activity (skip if admin_id not in admins table)
        try:
            cur.execute("SELECT username FROM admins WHERE id = %s", (admin_id,))

            admin = cur.fetchone()

            admin_name = admin['username'] if admin else f"Admin {admin_id}"

            if admin:
                log_activity(admin_id, admin_name, "Uploaded refund proof", "booking", booking_id, f"Marked as Refunded. Receipt: {url}")
        except Exception:
            pass

        

        commit_db()

        return jsonify({"message": "Refund proof uploaded and booking updated to Refunded.", "url": url}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



# Legacy vehicle routes removed to resolve duplicate endpoint conflicts.


@app.route('/admin/process-refund', methods=['POST'])
@app.route('/api/admin/process-refund', methods=['POST'])
def process_refund():
    """
    Record a manual refund (cash / GCash send-money / etc.) and notify the customer.
    Accepts JSON or multipart (for optional proof screenshot upload).
    """
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    import datetime as _dtmod

    ct = request.content_type or ''
    if 'multipart/form-data' in ct or 'application/x-www-form-urlencoded' in ct:
        form = request.form
        booking_id     = form.get('booking_id')
        extension_id   = form.get('extension_id')   # optional - for extension refunds
        admin_id       = form.get('admin_id')
        refund_amount  = form.get('refund_amount')
        refund_method  = form.get('refund_method', 'GCash')
        refund_ref     = form.get('refund_ref', '')
        refund_note    = form.get('refund_note', '')
    else:
        data = request.get_json(silent=True) or {}
        booking_id     = data.get('booking_id')
        extension_id   = data.get('extension_id')
        admin_id       = data.get('admin_id')
        refund_amount  = data.get('refund_amount')
        refund_method  = data.get('refund_method', 'GCash')
        refund_ref     = data.get('refund_ref', '')
        refund_note    = data.get('refund_note', '')

    if not booking_id or not admin_id or not refund_amount:
        return jsonify({"error": "booking_id, admin_id, and refund_amount are required"}), 400

    try:
        refund_amount_val = float(refund_amount)
        if refund_amount_val <= 0 or refund_amount_val > 1000000:
            return jsonify({"error": "Refund amount must be greater than 0 and at most 1,000,000"}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid refund amount"}), 400

    refund_method = str(refund_method or 'GCash')[:50]
    refund_ref = str(refund_ref or '')[:50]
    refund_note = str(refund_note or '')[:300]

    try:
        cur = get_cursor()

        # Ensure columns exist
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_proof_url TEXT")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_amount NUMERIC(12,2)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_method VARCHAR(100)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_ref VARCHAR(200)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_note TEXT")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMPTZ")
        commit_db()

        # Handle optional proof screenshot
        proof_url = None
        if 'proof' in request.files:
            from werkzeug.utils import secure_filename as _sf
            f = request.files['proof']
            if f and f.filename:
                _img_err = reject_non_image(f, 'Proof screenshot')
                if _img_err:
                    return _img_err
                fname = _sf(f"refund_{booking_id}_{int(_dtmod.datetime.now().timestamp())}_{f.filename}")
                fpath = os.path.join(app.config['UPLOAD_FOLDER'], fname)
                f.save(fpath)
                proof_url = f"/uploads/{fname}"

        # If this is an extension refund, mark the extension row
        if extension_id:
            cur.execute(
                "UPDATE booking_extensions SET admin_note = COALESCE(admin_note,'') || ' | Refunded: ' || %s WHERE id = %s",
                (f"PHP {refund_amount} via {refund_method} ref#{refund_ref}", extension_id)
            )

        # Update booking - mark payment_status as Refunded
        cur.execute("""
            UPDATE bookings
            SET payment_status   = 'Refunded',
                refund_amount    = %s,
                refund_method    = %s,
                refund_ref       = %s,
                refund_note      = %s,
                refund_proof_url = COALESCE(%s, refund_proof_url),
                refunded_at      = NOW()
            WHERE id = %s
        """, (float(refund_amount), refund_method, refund_ref or None,
              refund_note or None, proof_url, booking_id))

        # Get customer user_id for notification
        cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
        bk = cur.fetchone()

        # Log activity
        cur.execute("SELECT username FROM admins WHERE id = %s", (admin_id,))
        adm = cur.fetchone()
        admin_name = adm['username'] if adm else f"Admin {admin_id}"
        log_activity(admin_id, admin_name, "Processed refund", "booking", booking_id,
                     f"PHP {refund_amount} via {refund_method}. Ref: {refund_ref}")

        commit_db()

        # Notify customer
        if bk:
            try:
                from notifications import notification_service
                ref_display = f" (Ref: {refund_ref})" if refund_ref else ""
                notification_service.notify_user(
                    bk['user_id'],
                    "Refund Processed",
                    f"Your refund of PHP {float(refund_amount):,.2f} has been sent via {refund_method}{ref_display}. Booking #{booking_id}.",
                    'refund_processed'
                )
            except Exception:
                pass

        return jsonify({
            "message": f"Refund of PHP {float(refund_amount):,.2f} recorded successfully.",
            "booking_id": booking_id,
            "refund_amount": float(refund_amount),
            "refund_method": refund_method
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



# --- GPS TRACKING ROUTES ---

@app.route('/vehicles/<int:vehicle_id>/location', methods=['POST'])
@app.route('/api/vehicles/<int:vehicle_id>/location', methods=['POST'])
def update_vehicle_location(vehicle_id):
    """Update GPS coordinates and record trail history for a specific vehicle."""
    data = request.get_json(silent=True) or {}
    lat = data.get('latitude')
    lng = data.get('longitude')
    address = data.get('address')
    speed = data.get('speed', 0)
    gps_status = data.get('gps_status') or 'online'

    if lat is None or lng is None:
        return jsonify({"error": "Latitude and Longitude are required"}), 400

    try:
        lat = max(-90.0, min(90.0, float(lat)))
        lng = max(-180.0, min(180.0, float(lng)))
        speed = max(0.0, min(300.0, float(speed)))
        address = str(address).strip()[:255] if address else None
        gps_status = str(gps_status).strip()[:20]
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid GPS coordinate or speed values"}), 400

    try:
        cur = get_cursor()
        # 1. Update current vehicle record and any sibling records with matching plate_number
        cur.execute("SELECT plate_number FROM vehicles WHERE id = %s", (vehicle_id,))
        p_row = cur.fetchone()
        plate_num = p_row['plate_number'] if p_row else None
        target_ids = [vehicle_id]
        if plate_num:
            cur.execute("SELECT id FROM vehicles WHERE plate_number = %s", (plate_num,))
            s_rows = cur.fetchall()
            if s_rows:
                target_ids = [r['id'] for r in s_rows]

        placeholders = ','.join(['%s'] * len(target_ids))
        cur.execute(f"""
            UPDATE vehicles 
            SET latitude = %s,
                longitude = %s,
                last_gps_update = CURRENT_TIMESTAMP,
                last_address = COALESCE(%s, last_address),
                gps_status = %s
            WHERE id IN ({placeholders})
        """, (lat, lng, address, gps_status, *target_ids))

        # 2. Check last recorded point across all matching vehicle records
        cur.execute(f"""
            SELECT latitude, longitude, created_at
            FROM vehicle_gps_logs
            WHERE vehicle_id IN ({placeholders})
            ORDER BY id DESC LIMIT 1
        """, tuple(target_ids))
        last_log = cur.fetchone()

        should_log = True
        if last_log:
            lat_diff = abs(float(last_log['latitude']) - float(lat))
            lng_diff = abs(float(last_log['longitude']) - float(lng))
            elapsed_sec = 999999
            if last_log.get('created_at'):
                last_dt = last_log['created_at']
                try:
                    if hasattr(last_dt, 'timestamp'):
                        elapsed_sec = abs(datetime.now(timezone.utc).timestamp() - last_dt.timestamp())
                except Exception:
                    pass
            # If coordinates barely moved (< 10 meters ~ 0.0001 deg) and logged within last 15 minutes, skip redundant log
            if lat_diff < 0.0001 and lng_diff < 0.0001 and elapsed_sec < 900:
                should_log = False

        if should_log:
            cur.execute("""
                INSERT INTO vehicle_gps_logs (vehicle_id, latitude, longitude, speed, address, gps_status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
            """, (vehicle_id, lat, lng, speed, address, gps_status))

        commit_db()
        return jsonify({
            "message": "Location updated successfully",
            "vehicle_id": vehicle_id,
            "latitude": lat,
            "longitude": lng,
            "address": address,
            "gps_status": gps_status,
            "logged": should_log
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/gps-locations', methods=['GET'])
@app.route('/api/admin/gps-locations', methods=['GET'])
def get_all_gps_locations():
    """Fetch real-time or last known location for all vehicles."""
    admin_id = request.args.get('admin_id')
    try:
        cur = get_cursor()
        location_filter = None
        if admin_id and str(admin_id).strip().isdigit():
            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (int(admin_id),))
            adm = cur.fetchone()
            if adm and adm['role'] == 'admin' and adm['assigned_location']:
                location_filter = adm['assigned_location']

        query = """
            SELECT v.id, 
                   COALESCE(NULLIF(v.name, ''), CONCAT(v.brand, ' ', v.model), 'Vehicle #' || v.id) AS name,
                   v.plate_number, v.latitude, v.longitude, v.last_gps_update, v.last_address, v.gps_status, 
                   v.gps_device_token, v.gps_device_name, v.gps_server, v.status,
                   b.gps_tracking_consent, b.customer_name, b.status AS current_booking_status
            FROM vehicles v
            LEFT JOIN LATERAL (
                SELECT gps_tracking_consent, customer_name, status
                FROM bookings
                WHERE vehicle_id = v.id AND status IN ('Picked Up', 'Confirmed')
                ORDER BY id DESC LIMIT 1
            ) b ON TRUE
        """
        params = []
        if location_filter:
            query += " WHERE v.location = %s "
            params.append(location_filter)

        query += " ORDER BY v.id ASC"
        cur.execute(query, tuple(params))
        locations = cur.fetchall()

        results = []
        for loc in locations:
            d = dict(loc)
            if d.get('last_gps_update'):
                d['last_gps_update_iso'] = d['last_gps_update'].isoformat()
                d['last_gps_update_str'] = str(d['last_gps_update'])
            
            # Check if renter opted out of tracking during their active rental
            privacy_requested = (d.get('gps_tracking_consent') is False) and (d.get('current_booking_status') in ['Picked Up', 'Confirmed'])
            d['privacy_requested'] = bool(privacy_requested)
            d['privacy_renter'] = d.get('customer_name') if privacy_requested else None
            results.append(d)

        return jsonify(results), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/gps-privacy-status', methods=['GET'])
@app.route('/api/gps-privacy-status', methods=['GET'])
def get_gps_privacy_status():
    """Returns mapping of vehicles currently under an active rental whose renter requested privacy."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT v.id, v.brand, v.model, v.plate_number, v.gps_device_name,
                   b.gps_tracking_consent, b.customer_name, b.status AS booking_status
            FROM vehicles v
            INNER JOIN bookings b ON b.vehicle_id = v.id AND b.status IN ('Picked Up', 'Confirmed')
            WHERE b.gps_tracking_consent = FALSE
            ORDER BY b.id DESC
        """)
        rows = cur.fetchall()
        privacy_map = {}
        for r in rows:
            privacy_map[str(r['id'])] = {
                "privacy_requested": True,
                "customer_name": r.get('customer_name') or "Renter",
                "brand": r.get('brand'),
                "model": r.get('model'),
                "plate_number": r.get('plate_number'),
                "gps_device_name": r.get('gps_device_name')
            }
        return jsonify(privacy_map), 200
    except Exception as e:
        return jsonify({}), 200
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/vehicles/<int:vehicle_id>/gps-history', methods=['GET'])
@app.route('/api/vehicles/<int:vehicle_id>/gps-history', methods=['GET'])
def get_vehicle_gps_history(vehicle_id):
    """Fetch breadcrumb trip history logs for a specific vehicle."""
    try:
        limit = max(1, min(int(request.args.get('limit', 100) or 100), 500))
    except (ValueError, TypeError):
        limit = 100
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    try:
        cur = get_cursor()

        # Check if vehicle has siblings by plate_number (e.g. duplicate vehicle records)
        cur.execute("SELECT plate_number FROM vehicles WHERE id = %s", (vehicle_id,))
        p_row = cur.fetchone()
        target_ids = [vehicle_id]
        if p_row and p_row.get('plate_number'):
            cur.execute("SELECT id FROM vehicles WHERE plate_number = %s", (p_row['plate_number'],))
            s_rows = cur.fetchall()
            if s_rows:
                target_ids = [r['id'] for r in s_rows]

        placeholders = ','.join(['%s'] * len(target_ids))
        query = f"""
            SELECT id, vehicle_id, latitude, longitude, speed, address, gps_status, created_at
            FROM vehicle_gps_logs
            WHERE vehicle_id IN ({placeholders})
        """
        params = list(target_ids)

        if start_date:
            query += " AND created_at >= %s"
            params.append(start_date)
        if end_date:
            query += " AND created_at <= %s"
            params.append(end_date)

        query += " ORDER BY id DESC LIMIT %s"
        params.append(limit)

        cur.execute(query, tuple(params))
        rows = cur.fetchall()
        cur.close()

        results = []
        for r in rows:
            d = dict(r)
            if d.get('created_at'):
                d['created_at_iso'] = d['created_at'].isoformat()
                d['created_at_str'] = str(r['created_at'])
            results.append(d)

        return jsonify({
            "vehicle_id": vehicle_id,
            "total_points": len(results),
            "logs": results
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/gps/sync-all', methods=['GET', 'POST'])
@app.route('/api/admin/gps/sync-all', methods=['GET', 'POST'])
def sync_all_fleet_gps():
    """
    Server-side fleet GPS telemetry harvester. Queries Blynk IoT cloud directly
    for active units (pins v1-v4 for Montero, pins v5-v8 for Vios DBJ 9483),
    updates current coordinates, and logs breadcrumbs into vehicle_gps_logs.
    """
    import urllib.request
    import json
    from datetime import datetime, timezone
    token = '6fub_AeSZfywBab9j-d7KRXWKFPMwIxz'
    server = 'sgp1.blynk.cloud'
    url = f"https://{server}/external/api/get?token={token}&v1&v2&v3&v4&v5&v6&v7&v8"
    
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode('utf-8'))
    except Exception as e:
        return jsonify({"error": f"Blynk fetch failed: {e}"}), 502

    results = {}
    try:
        cur = get_cursor()

        # Unit 1: Montero (DUY 6527 -> veh 12)
        raw_lat1 = str(data.get('v1', '')).strip()
        raw_lng1 = str(data.get('v2', '')).strip()
        if raw_lat1 and raw_lat1 != '0' and 'ENCRYPTED' not in raw_lat1:
            try:
                lat1 = float(raw_lat1)
                lng1 = float(raw_lng1)
                if -90 <= lat1 <= 90 and -180 <= lng1 <= 180 and (lat1 != 0 or lng1 != 0):
                    cur.execute("SELECT id FROM vehicles WHERE plate_number ILIKE '%DUY%' OR id = 12 LIMIT 1")
                    v1_row = cur.fetchone()
                    v1_id = v1_row['id'] if v1_row else 12
                    
                    cur.execute("""
                        UPDATE vehicles 
                        SET latitude = %s, longitude = %s, last_gps_update = CURRENT_TIMESTAMP, gps_status = 'online'
                        WHERE id = %s
                    """, (lat1, lng1, v1_id))

                    cur.execute("SELECT latitude, longitude, created_at FROM vehicle_gps_logs WHERE vehicle_id = %s ORDER BY id DESC LIMIT 1", (v1_id,))
                    last_l1 = cur.fetchone()
                    should_log1 = True
                    if last_l1:
                        lat_diff = abs(float(last_l1['latitude']) - lat1)
                        lng_diff = abs(float(last_l1['longitude']) - lng1)
                        elapsed = 999999
                        if last_l1.get('created_at') and hasattr(last_l1['created_at'], 'timestamp'):
                            elapsed = abs(datetime.now(timezone.utc).timestamp() - last_l1['created_at'].timestamp())
                        if lat_diff < 0.0001 and lng_diff < 0.0001 and elapsed < 900:
                            should_log1 = False
                    if should_log1:
                        cur.execute("""
                            INSERT INTO vehicle_gps_logs (vehicle_id, latitude, longitude, speed, address, gps_status, created_at)
                            VALUES (%s, %s, %s, 0, 'Auto-Recorded Point', 'online', NOW())
                        """, (v1_id, lat1, lng1))
                    results['unit_1'] = {'lat': lat1, 'lng': lng1, 'logged': should_log1}
            except Exception as e1:
                results['unit_1_err'] = str(e1)

        # Unit 2: Vios (DBJ 9483 -> veh 18 & 35)
        raw_lat2 = str(data.get('v5', '')).strip()
        raw_lng2 = str(data.get('v6', '')).strip()
        if raw_lat2 and raw_lat2 != '0' and 'ENCRYPTED' not in raw_lat2:
            try:
                lat2 = float(raw_lat2)
                lng2 = float(raw_lng2)
                if -90 <= lat2 <= 90 and -180 <= lng2 <= 180 and (lat2 != 0 or lng2 != 0):
                    cur.execute("SELECT id FROM vehicles WHERE plate_number ILIKE '%DBJ%'")
                    v2_rows = cur.fetchall()
                    v2_ids = [r['id'] for r in v2_rows] or [18]
                    
                    for v_id in v2_ids:
                        cur.execute("""
                            UPDATE vehicles 
                            SET latitude = %s, longitude = %s, last_gps_update = CURRENT_TIMESTAMP, gps_status = 'online'
                            WHERE id = %s
                        """, (lat2, lng2, v_id))

                    placeholders2 = ','.join(['%s']*len(v2_ids))
                    cur.execute(f"SELECT latitude, longitude, created_at FROM vehicle_gps_logs WHERE vehicle_id IN ({placeholders2}) ORDER BY id DESC LIMIT 1", tuple(v2_ids))
                    last_l2 = cur.fetchone()
                    should_log2 = True
                    if last_l2:
                        lat_diff = abs(float(last_l2['latitude']) - lat2)
                        lng_diff = abs(float(last_l2['longitude']) - lng2)
                        elapsed = 999999
                        if last_l2.get('created_at') and hasattr(last_l2['created_at'], 'timestamp'):
                            elapsed = abs(datetime.now(timezone.utc).timestamp() - last_l2['created_at'].timestamp())
                        if lat_diff < 0.0001 and lng_diff < 0.0001 and elapsed < 900:
                            should_log2 = False
                    if should_log2:
                        cur.execute("""
                            INSERT INTO vehicle_gps_logs (vehicle_id, latitude, longitude, speed, address, gps_status, created_at)
                            VALUES (%s, %s, %s, 0, 'Auto-Recorded Point', 'online', NOW())
                        """, (18, lat2, lng2))
                    results['unit_2'] = {'lat': lat2, 'lng': lng2, 'logged': should_log2}
            except Exception as e2:
                results['unit_2_err'] = str(e2)

        commit_db()
        return jsonify({"success": True, "sync": results}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/vehicles/<int:vehicle_id>/gps-config', methods=['GET'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/gps-config', methods=['GET'])
def get_vehicle_gps_config(vehicle_id):
    """Fetch GPS tracker configuration for a specific vehicle."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, name, plate_number, gps_device_token, gps_device_name, gps_server, status, last_gps_update, last_address, gps_status
            FROM vehicles WHERE id = %s
        """, (vehicle_id,))
        veh = cur.fetchone()
        cur.close()
        if not veh:
            return jsonify({"error": "Vehicle not found"}), 404
        d = dict(veh)
        d['gps_server'] = d.get('gps_server') or 'sgp1.blynk.cloud'
        return jsonify(d), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/vehicles/<int:vehicle_id>/gps-config', methods=['PUT'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/gps-config', methods=['PUT'])
def update_vehicle_gps_config(vehicle_id):
    """Update GPS tracker device configuration for a vehicle."""
    data = request.get_json(silent=True) or {}
    req_admin_id = request.headers.get('X-Admin-Id') or request.args.get('requester_id')
    if req_admin_id:
        try:
            _chk_cur = get_cursor()
            _chk_cur.execute("SELECT role FROM users WHERE id = %s", (int(req_admin_id),))
            _r_row = _chk_cur.fetchone()
            _chk_cur.close()
            if _r_row and (_r_row.get('role') or '').lower() == 'consignor':
                return jsonify({"error": "Unauthorized. Consignors are not permitted to modify GPS tracker configurations."}), 403
        except Exception:
            pass
    token = (data.get('gps_device_token') or '').strip()
    name = (data.get('gps_device_name') or '').strip()
    server = (data.get('gps_server') or 'sgp1.blynk.cloud').strip()

    try:
        cur = get_cursor()
        cur.execute("""
            UPDATE vehicles
            SET gps_device_token = %s,
                gps_device_name = %s,
                gps_server = %s
            WHERE id = %s
        """, (token or None, name or None, server or 'sgp1.blynk.cloud', vehicle_id))
        commit_db()
        cur.close()
        return jsonify({
            "message": "GPS configuration saved successfully",
            "vehicle_id": vehicle_id,
            "gps_device_token": token,
            "gps_device_name": name,
            "gps_server": server
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/vehicle/<int:vehicle_id>', methods=['GET'])
@app.route('/api/vehicle/<int:vehicle_id>', methods=['GET'])
def get_vehicle(vehicle_id):

    user_id = request.args.get('user_id')
    if user_id:
        try:
            user_id = int(user_id)
        except (ValueError, TypeError):
            user_id = None

    try:

        cur = get_cursor()

        # Fetch vehicle details

        cur.execute("SELECT * FROM vehicles WHERE id = %s", (vehicle_id,))

        vehicle = cur.fetchone()

        

        if vehicle:

            vehicle_dict: typing.Dict[str, typing.Any] = dict(vehicle)

            

            # Fetch reviews

            cur.execute("""

                SELECT r.*, u.full_name, u.profile_picture 

                FROM reviews r

                JOIN users u ON r.user_id = u.id

                WHERE r.vehicle_id = %s

                ORDER BY r.created_at DESC

            """, (vehicle_id,))

            reviews = cur.fetchall()

            vehicle_dict['reviews'] = [dict(r) for r in reviews]

            

            # Avg Rating

            cur.execute("SELECT AVG(rating) as avg_rating FROM reviews WHERE vehicle_id = %s", (vehicle_id,))

            avg_row = cur.fetchone()

            avg = avg_row['avg_rating'] if avg_row else None

            vehicle_dict['avg_rating'] = float(avg) if avg else 0

            

            # Favorite status

            vehicle_dict['is_favorite'] = False

            if user_id and user_id != 'null':

                cur.execute("SELECT * FROM favorites WHERE user_id = %s AND vehicle_id = %s", (user_id, vehicle_id))

                if cur.fetchone():

                    vehicle_dict['is_favorite'] = True

            

            # Fetch Gallery Images

            try:

                cur.execute("SELECT id, image_path, is_primary, order_index FROM vehicle_images WHERE vehicle_id = %s ORDER BY order_index ASC, id ASC", (vehicle_id,))

                gallery_images = cur.fetchall()

            except Exception:

                cur.execute("SELECT id, image_path, is_primary, id as order_index FROM vehicle_images WHERE vehicle_id = %s ORDER BY id ASC", (vehicle_id,))

                gallery_images = cur.fetchall()



            vehicle_dict['gallery'] = [row['image_path'] for row in gallery_images]

            vehicle_dict['gallery_details'] = [dict(row) for row in gallery_images]



            # Fetch globally active Pickup Instructions

            cur.execute("SELECT description FROM pickup_instructions")

            instructions = cur.fetchall()

            vehicle_dict['pickup_instructions'] = [row['description'] for row in instructions]

                    

            return jsonify(vehicle_dict), 200

        else:

            return jsonify({"error": "Vehicle not found"}), 404

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/vehicles/images/<int:image_id>', methods=['DELETE'])
@app.route('/api/vehicles/images/<int:image_id>', methods=['DELETE'])
def delete_vehicle_image(image_id):


    try:

        cur = get_cursor()

        # Get path to delete from Supabase if needed (optional for now as we just clear from DB)

        cur.execute("SELECT image_path, vehicle_id FROM vehicle_images WHERE id = %s", (image_id,))

        img = cur.fetchone()

        if not img:

            return jsonify({"error": "Image not found"}), 404

        

        path = img['image_path']

        v_id = img['vehicle_id']

        

        # Delete from DB

        cur.execute("DELETE FROM vehicle_images WHERE id = %s", (image_id,))

        

        # Check if we need to update the main vehicle image

        cur.execute("SELECT vehicle_image, name FROM vehicles WHERE id = %s", (v_id,))

        v_row = cur.fetchone()

        if v_row and v_row['vehicle_image'] == path:

            # Pick another image as primary if exists

            try:

                cur.execute("SELECT image_path FROM vehicle_images WHERE vehicle_id = %s ORDER BY order_index ASC, id ASC LIMIT 1", (v_id,))

                next_img = cur.fetchone()

            except Exception:

                cur.execute("SELECT image_path FROM vehicle_images WHERE vehicle_id = %s ORDER BY id ASC LIMIT 1", (v_id,))

                next_img = cur.fetchone()

            

            new_path = next_img['image_path'] if next_img else ''

            cur.execute("UPDATE vehicles SET vehicle_image = %s WHERE id = %s", (new_path, v_id))



        commit_db()



        # Log activity

        log_activity(

            admin_id=0, 

            admin_name='System/Admin', 

            action='DELETE_VEHICLE_IMAGE',

            target_type='VEHICLE',

            target_id=str(v_id),

            details=f"Deleted an image from vehicle: {v_row['name'] if v_row else v_id}"

        )



        return jsonify({"message": "Image deleted"}), 200

    except Exception as e:

        print(f"DELETE IMAGE ERROR: {e}")

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/vehicles/<int:vehicle_id>/images/order', methods=['PUT'])
@app.route('/api/vehicles/<int:vehicle_id>/images/order', methods=['PUT'])
def update_image_order(vehicle_id):
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}

    order = data.get('order') # Expecting list of image IDs in order

    if not order:

        return jsonify({"error": "Order list is required"}), 400

    if not isinstance(order, list):
        return jsonify({"error": "Order must be a list of image IDs"}), 400
    if len(order) > 50:
        return jsonify({"error": "Order list exceeds maximum limit (50)"}), 400

    try:

        cur = get_cursor()

        for index, img_id in enumerate(order):

            try:

                cur.execute("UPDATE vehicle_images SET order_index = %s WHERE id = %s AND vehicle_id = %s", (index, img_id, vehicle_id))

            except Exception:

                # Can't update order if column missing

                pass

        

        # Update primary image to be the first in order

        cur.execute("SELECT image_path FROM vehicle_images WHERE vehicle_id = %s ORDER BY order_index ASC, id ASC LIMIT 1", (vehicle_id,))

        first = cur.fetchone()

        if first:

            cur.execute("UPDATE vehicles SET vehicle_image = %s WHERE id = %s", (first['image_path'], vehicle_id))

            

        commit_db()

        return jsonify({"message": "Order updated"}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/maintenance/migrate', methods=['GET'])
@app.route('/api/maintenance/migrate', methods=['GET'])
def run_migration():
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE vehicle_images ADD COLUMN IF NOT EXISTS order_index INTEGER DEFAULT 0;")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';")
        commit_db()
        migrate_archive_columns()
        return jsonify({"message": "Migration successful"}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/book', methods=['POST'])
@app.route('/api/book', methods=['POST'])
def book():

    data = request.json

    try:

        user_id = data.get('user_id')

        vehicle_id = data.get('vehicle_id')

        start_date = data.get('start_date')

        end_date = data.get('end_date')

        pickup_location = data.get('pickup_location')

        rental_type = data.get('rental_type')

        

        cur = get_cursor()

        # ── Outstanding Balance & Penalty Guard ─────────────────────────────
        cur.execute("""
            SELECT id, total_price, balance_amount, penalty_amount
            FROM bookings
            WHERE user_id = %s
              AND balance_amount > 0
              AND status NOT IN ('Cancelled', 'Rejected')
              AND payment_status NOT IN ('Refund Pending', 'Refunded', 'Cancelled')
            ORDER BY id DESC LIMIT 1
        """, (user_id,))
        unpaid_bk = cur.fetchone()
        if unpaid_bk:
            cur.execute("SELECT value FROM settings WHERE key = 'block_booking_on_unpaid_penalty'")
            setting_row = cur.fetchone()
            block_enabled = (setting_row.get('value', 'true').lower() in ('true', '1', 'yes')) if setting_row else True
            if block_enabled:
                u_bid = unpaid_bk.get('id') or unpaid_bk.get('booking_id')
                u_bal = float(unpaid_bk.get('balance_amount') or 0)
                return jsonify({
                    "success": False,
                    "error": "Outstanding Balance Required",
                    "message": f"You have an outstanding balance / unpaid penalty of PHP {u_bal:,.2f} on Booking #{u_bid}. Please settle your balance before booking another vehicle.",
                    "unpaid_booking_id": u_bid,
                    "balance_amount": u_bal,
                    "has_unpaid_balance": True,
                    "reason": "unpaid_balance"
                }), 200

        # ── Violation Suspension Guard ──────────────────────────────────────
        cur.execute("""
            SELECT violation_strikes, booking_suspension_until,
                   violation_permanently_restricted, violation_commitment_fee_required
            FROM users WHERE id = %s
        """, (user_id,))
        vrow = cur.fetchone()
        if vrow:
            perm = bool(vrow.get('violation_permanently_restricted'))
            sus_until = vrow.get('booking_suspension_until')
            if perm:
                return jsonify({
                    'success': False,
                    'error': 'Your account has been permanently restricted from booking due to repeated payment violations. Please contact support.',
                    'suspended': True,
                    'suspension_type': 'permanent'
                }), 200
            if sus_until:
                from datetime import timezone as _tz
                import datetime as _dt_mod
                now_utc = _dt_mod.datetime.now(_tz.utc)
                if sus_until.tzinfo is None:
                    sus_until = sus_until.replace(tzinfo=_tz.utc)
                if now_utc < sus_until:
                    return jsonify({
                        'success': False,
                        'error': f'Your account is temporarily suspended from booking until {sus_until.strftime("%B %d, %Y %I:%M %p")} UTC due to unpaid booking violations.',
                        'suspended': True,
                        'suspension_until': sus_until.isoformat(),
                        'suspension_type': 'temporary'
                    }), 200
                else:
                    # Suspension expired — auto-lift it
                    cur.execute("UPDATE users SET booking_suspension_until = NULL WHERE id = %s", (user_id,))

        # Security Check: Driver's License Verification (Must be 2 = Verified if requirement is strict)

        cur.execute("SELECT is_verified FROM users WHERE id = %s", (user_id,))

        user_status = cur.fetchone()

        # Check if strict license verification is required
        cur.execute("SELECT value FROM settings WHERE key = 'require_license_verification'")
        req_row = cur.fetchone()
        require_license_verification = (req_row['value'] == 'true') if req_row else True

        if require_license_verification:

            if not user_status or user_status['is_verified'] != 2:

                msg = "Your driver's license must be APPROVED by an admin before you can book." if user_status and user_status['is_verified'] == 1 else "Please upload your driver's license to proceed."

                return jsonify({

                    "error": "Account not verified.", 

                    "message": msg,

                    "is_verified": user_status['is_verified'] if user_status else 0

                }), 403

        # 1 booking per account - reject if user already has an active booking

        cur.execute("""
            SELECT id, status FROM bookings
            WHERE user_id = %s
              AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
            LIMIT 1
        """, (user_id,))

        existing = cur.fetchone()

        if existing:

            return jsonify({
                "error": "You already have an active booking (#{id}, status: {status}). "
                         "Please complete or cancel it before making a new booking.".format(
                             id=existing['id'], status=existing['status'])
            }), 409



        # ── Overlap guard: reject if the requested vehicle_id already has an active booking that overlaps (minute precision) ──
        _req_st = (data.get('pickup_time') or data.get('start_time') or '08:00').strip()
        _req_et = _req_st
        cur.execute("""
            SELECT id, start_date, end_date, start_time, end_time, status,
                   (end_date + INTERVAL '1 day')::date AS next_available
            FROM bookings
            WHERE vehicle_id = %s
              AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
              AND start_date <= %s
              AND end_date >= %s
            ORDER BY start_date ASC
        """, (vehicle_id, end_date, start_date))

        b_candidates = cur.fetchall()
        for overlap in b_candidates:
            if check_booking_collision(
                overlap['start_date'], overlap.get('start_time'), overlap['end_date'], overlap.get('end_time'),
                start_date, _req_st, end_date, _req_et
            ):
                o = dict(overlap)
                st_info = f" {o['start_time']}" if o.get('start_time') else ""
                et_info = f" {o['end_time']}" if o.get('end_time') else ""
                return jsonify({
                    "error": "This vehicle is already booked from {start}{st} to {end}{et} (status: {status}). "
                             "It will be available again from {next}.".format(
                                 start=str(o['start_date']), st=st_info, end=str(o['end_date']), et=et_info,
                                 status=o['status'], next=str(o['next_available']))
                }), 409

        # ── Booking duration limit check (Inclusive Days: start to end inclusive) ──
        try:
            from datetime import datetime as _dt
            s_date = _dt.strptime(str(start_date)[:10], '%Y-%m-%d').date()
            e_date = _dt.strptime(str(end_date)[:10], '%Y-%m-%d').date()
            raw_days = (e_date - s_date).days
            if raw_days < 0:
                return jsonify({"error": "Return date cannot be before pickup date."}), 400
            booking_days = raw_days + 1

            cur.execute("SELECT value FROM settings WHERE key = 'max_booking_duration_days'")
            mb_row = cur.fetchone()
            max_days = int(mb_row['value']) if mb_row and mb_row['value'] else 730

            if booking_days > max_days:
                return jsonify({
                    "error": f"Booking duration ({booking_days} days) exceeds the maximum allowed limit of {max_days} days."
                }), 400
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid date format for start_date or end_date."}), 400

        # Category Auto-Assignment Logic

        # Get category info from the representative vehicle_id
        cur.execute("SELECT brand, model, status FROM vehicles WHERE id = %s", (vehicle_id,))
        category = cur.fetchone()
        if not category:
            return jsonify({"error": "Invalid vehicle category."}), 404

        req_status = (category.get('status') or '').strip().lower()
        if req_status in ('maintenance', 'repair', 'service', 'sold', 'unavailable', 'inactive', 'disabled'):
            return jsonify({"error": f"Vehicle is currently {category['status']} and cannot be booked."}), 400

        # Find first available unit in this category for the given dates with transactional row lock
        conn = get_db()
        with conn.transaction():
            cur.execute("""
                SELECT id FROM vehicles 
                WHERE brand = %s AND model = %s 
                AND LOWER(status) NOT IN ('maintenance', 'repair', 'service', 'sold', 'unavailable', 'inactive', 'disabled')
                AND id NOT IN (
                    SELECT vehicle_id FROM bookings 
                    WHERE status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
                    AND (start_date <= %s AND end_date >= %s)
                )
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """, (category['brand'], category['model'], end_date, start_date))

            available_unit = cur.fetchone()
            if not available_unit:
                return jsonify({"error": "No units available for this model on the selected dates."}), 400

            

            # Use the actual available unit ID for the booking

            final_vehicle_id = available_unit['id']



            # Granular locations

            pickup_province = data.get('pickup_province')

            pickup_municipality = data.get('pickup_municipality')

            pickup_barangay = data.get('pickup_barangay')

            return_province = data.get('return_province')

            return_municipality = data.get('return_municipality')

            return_barangay = data.get('return_barangay')

            pickup_time = data.get('pickup_time') or data.get('start_time') or '06:00'

            return_time = pickup_time

            service_type = data.get('service_type', 'pickup')



            # New fields
            destination = (data.get('destination') or '').strip()
            if destination:
                ok_dest, err_dest, destination = _validate_address_py(destination, "Destination (San Dadalhin)", min_len=3, max_len=100)
                if not ok_dest:
                    return jsonify({"error": err_dest}), 400
            rental_purpose = (data.get('rental_purpose') or data.get('purpose_of_rental') or '').strip()[:100]
            # Recalculate and validate pricing server-side to prevent client-side price tampering
            cur.execute("SELECT daily_rate FROM vehicles WHERE id = %s", (final_vehicle_id,))
            veh_row = cur.fetchone()
            daily_rate = float(veh_row['daily_rate']) if veh_row and veh_row.get('daily_rate') else 0.0
            computed_days = max(1, booking_days)
            server_base_price = daily_rate * computed_days

            # Safe addons parsing & computation
            raw_addons = data.get('addons', [])
            if isinstance(raw_addons, str):
                addon_list = [a.strip() for a in raw_addons.split(',') if a.strip()]
            elif isinstance(raw_addons, list):
                addon_list = [str(a).strip() for a in raw_addons if a]
            else:
                addon_list = []
            addons = ",".join(addon_list)

            server_addon_price = 0.0
            if addon_list:
                for ad in addon_list:
                    cur.execute("SELECT price_per_day FROM addons WHERE name ILIKE %s OR id::text = %s", (ad, ad))
                    ad_row = cur.fetchone()
                    if ad_row and ad_row.get('price_per_day'):
                        server_addon_price += float(ad_row['price_per_day']) * computed_days
            if server_addon_price <= 0 and data.get('addon_price'):
                try:
                    server_addon_price = max(0.0, float(data.get('addon_price') or 0.0))
                except Exception:
                    server_addon_price = 0.0

            try:
                driver_fee = max(0.0, float(data.get('driver_fee', 0.00) or 0.00))
            except Exception:
                driver_fee = 0.00
            if rental_type == 'With Driver' and driver_fee <= 0:
                driver_fee = float(755.0 * computed_days)

            try:
                delivery_fee = max(0.0, float(data.get('delivery_fee', 0.00) or 0.00))
            except Exception:
                delivery_fee = 0.00

            # Validate and cap loyalty points
            try:
                points_redeemed = max(0, int(data.get('points_redeemed', 0) or 0))
            except (ValueError, TypeError):
                points_redeemed = 0
            if points_redeemed > 0:
                cur.execute("SELECT loyalty_points FROM users WHERE id = %s", (user_id,))
                user_pts = cur.fetchone()
                if not user_pts or int(user_pts['loyalty_points'] or 0) < points_redeemed:
                    return jsonify({"error": "Insufficient loyalty points"}), 400

            discount = float(points_redeemed)  # 1 point = PHP 1 discount

            tax_amount = 0.0
            if data.get('tax_amount'):
                try:
                    tax_amount = max(0.0, float(data.get('tax_amount') or 0.0))
                except Exception:
                    tax_amount = 0.0

            insurance_type = str(data.get('insurance_type') or 'Basic Protection').strip()
            insurance_price = 0.0
            if data.get('insurance_price') is not None:
                try:
                    insurance_price = max(0.0, float(data.get('insurance_price') or 0.0))
                except Exception:
                    insurance_price = 0.0

            discount_amount = 0.0
            if data.get('discount_amount') is not None:
                try:
                    discount_amount = max(0.0, float(data.get('discount_amount') or 0.0))
                except Exception:
                    discount_amount = 0.0

            base_price = server_base_price if server_base_price > 0 else float(data.get('base_price') or 0.0)
            addon_price = server_addon_price
            server_total = max(0.0, base_price + addon_price + driver_fee + delivery_fee + tax_amount + insurance_price - discount - discount_amount)

            # Prevent price tampering: client total_price cannot be arbitrarily lower than server total
            total_price = server_total if server_total > 0 else float(data.get('total_price') or 0.0)
            points_earned = int(total_price / 100)

            # Check Regular Customer Status for Downpayment Exemption
            cur.execute("""
                SELECT u.is_regular_customer, u.regular_customer_manual,
                       (SELECT COUNT(*) FROM bookings WHERE user_id = u.id AND LOWER(status) = 'completed') AS completed_count
                FROM users u WHERE u.id = %s
            """, (user_id,))
            user_reg_info = cur.fetchone()
        
            cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify', 'regular_customer_downpayment_exempt')")
            reg_settings = {s['key']: s['value'] for s in cur.fetchall()}
            min_bk = int(reg_settings.get('regular_customer_min_bookings', '3') or 3)
            auto_qual = reg_settings.get('regular_customer_auto_qualify', 'true').lower() == 'true'
            dp_exempt_enabled = reg_settings.get('regular_customer_downpayment_exempt', 'true').lower() == 'true'
        
            is_user_regular = False
            if user_reg_info:
                if user_reg_info.get('regular_customer_manual'):
                    is_user_regular = True
                elif auto_qual and int(user_reg_info.get('completed_count', 0) or 0) >= min_bk:
                    is_user_regular = True
                if is_user_regular and not user_reg_info.get('is_regular_customer'):
                    cur.execute("UPDATE users SET is_regular_customer = TRUE WHERE id = %s", (user_id,))

            req_pay_type = data.get('payment_type', 'Full')
            if is_user_regular and dp_exempt_enabled and req_pay_type in ('Pay on Pickup', 'Regular Customer', 'Downpayment Exempt', '0_dp'):
                payment_type = 'Pay on Pickup'
                payment_status = 'Pending Payment'
                amount_paid = 0.00
                balance_amount = float(total_price or 0)
            elif req_pay_type == 'Downpayment':
                payment_type = 'Downpayment'
                payment_status = 'Downpayment unpaid'
                amount_paid = 0.00
                balance_amount = float(total_price or 0)
            else:
                payment_type = req_pay_type
                payment_status = 'Pending Payment'
                amount_paid = 0.00
                balance_amount = float(total_price or 0)

            raw_gps_consent = data.get('gps_tracking_consent', True)
            if isinstance(raw_gps_consent, str):
                gps_tracking_consent = raw_gps_consent.lower() not in ['false', '0', 'no', 'off']
            else:
                gps_tracking_consent = bool(raw_gps_consent) if raw_gps_consent is not None else True

            cur.execute("""
                INSERT INTO bookings (
                    user_id, vehicle_id, start_date, end_date, pickup_location, rental_type, addons, 
                    base_price, addon_price, tax_amount, total_price, status,
                    pickup_province, pickup_municipality, pickup_barangay,
                    return_province, return_municipality, return_barangay,
                    start_time, end_time, service_type, delivery_fee, points_redeemed, points_earned,
                    destination, rental_purpose, payment_type, payment_status, amount_paid, balance_amount,
                    driver_fee, gps_tracking_consent, insurance_type, insurance_price, discount_amount
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Pending', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (user_id, final_vehicle_id, start_date, end_date, pickup_location, rental_type, addons, 
                  base_price, addon_price, tax_amount, total_price,
                  pickup_province, pickup_municipality, pickup_barangay,
                  return_province, return_municipality, return_barangay,
                  pickup_time, return_time, service_type, delivery_fee, points_redeemed, points_earned,
                  destination, rental_purpose, payment_type, payment_status, amount_paid, balance_amount,
                  driver_fee, gps_tracking_consent, insurance_type, insurance_price, discount_amount))

            booking_id = cur.fetchone()['id']
        social_media_platform = (data.get('social_media_platform') or '').strip()
        social_media_account = (data.get('social_media_account') or '').strip()
        social_media_link = (data.get('social_media_link') or '').strip()
        if social_media_platform or social_media_account or social_media_link:
            cur.execute("""
                UPDATE bookings 
                SET social_media_platform = %s, social_media_account = %s, social_media_link = %s 
                WHERE id = %s
            """, (social_media_platform, social_media_account, social_media_link, booking_id))
            if user_id:
                cur.execute("""
                    UPDATE users 
                    SET social_media_platform = %s, social_media_account = %s, social_media_link = %s 
                    WHERE id = %s
                """, (social_media_platform, social_media_account, social_media_link, user_id))

            # Deduct loyalty points immediately
            if points_redeemed > 0:
                cur.execute("UPDATE users SET loyalty_points = loyalty_points - %s WHERE id = %s", (points_redeemed, user_id))

        


        

            # Update vehicle status to 'Booked'

            cur.execute("UPDATE vehicles SET status = 'Booked' WHERE id = %s", (final_vehicle_id,))


        

        commit_db()

        return jsonify({"message": "Booking created", "booking_id": booking_id}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/legacy-payment', methods=['POST'])
@app.route('/api/legacy-payment', methods=['POST'])
def legacy_payment():

    try:

        booking_id = request.form.get('booking_id')

        amount = request.form.get('amount')

        method = request.form.get('method')

        reference_number = request.form.get('reference_number', '')

        

        cur = get_cursor()

        

        # Security Check: Verification Status

        cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))

        booking_row = cur.fetchone()

        if booking_row:

            cur.execute("SELECT is_verified FROM users WHERE id = %s", (booking_row['user_id'],))

            user_status = cur.fetchone()

            if not user_status or user_status['is_verified'] != 2:

                return jsonify({

                    "error": "Account not verified", 

                    "message": "Your account must be fully verified by an admin before completing payment."

                }), 403

        

        try:
            valid_amount = float(str(amount).replace(',', '').strip())
            if valid_amount <= 0:
                return jsonify({"error": "Payment amount must be greater than zero."}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid payment amount."}), 400

        filepath = ""
        if 'payment_proof' in request.files:
            file = request.files['payment_proof']
            if file and file.filename:
                _err = reject_non_image(file, "Payment proof", max_mb=15)
                if _err:
                    return _err
                filename = secure_filename(f"proof_{booking_id}_{int(datetime.now().timestamp())}_{file.filename}")
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                file.save(filepath)
                filepath = filename

        cur = get_cursor()
        cur.execute("""
            INSERT INTO payments(booking_id, amount, method, reference_number, payment_proof, status)
            VALUES(%s, %s, %s, %s, %s, %s)
        """, (booking_id, valid_amount, method, reference_number, filepath, 'Completed'))

        # Also update booking status and balances safely
        cur.execute("""
            UPDATE bookings
            SET status = 'Confirmed',
                amount_paid = COALESCE(amount_paid, 0) + %s,
                balance_amount = GREATEST(0.0, COALESCE(balance_amount, total_price) - %s),
                payment_status = CASE 
                    WHEN (COALESCE(balance_amount, total_price) - %s) <= 0.01 THEN 'Paid'
                    ELSE 'Partially Paid'
                END
            WHERE id = %s
        """, (valid_amount, valid_amount, valid_amount, booking_id))

        


        

        # Ensure vehicle status is 'Booked'

        cur.execute("UPDATE vehicles SET status='Booked' WHERE id=(SELECT vehicle_id FROM bookings WHERE id=%s)", (booking_id,))


        

        # Get details for receipt email
        cur.execute("""
            SELECT b.id, u.email, u.full_name, v.brand, v.model,
                   b.start_date, b.end_date, b.total_price, b.amount_paid,
                   b.addons, b.insurance_type, b.insurance_price,
                   b.base_price, b.addon_price, b.discount_amount,
                   b.payment_type, b.balance_amount,
                   p.reference_number, p.method
            FROM bookings b
            JOIN users u ON b.user_id = u.id
            JOIN vehicles v ON b.vehicle_id = v.id
            JOIN payments p ON p.booking_id = b.id
            WHERE b.id = %s
            ORDER BY p.id DESC LIMIT 1
        """, (booking_id,))

        details = cur.fetchone()

        

        if details:

            details_dict = dict(details)

            send_receipt_email(details['email'], details_dict)

            

            commit_db()

            # Send in-app notifications after successful commit
            try:
                user_id_sms = details_dict.get('user_id') or (booking_row['user_id'] if booking_row else None)
                if not user_id_sms:
                    cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
                    bk_row = cur.fetchone()
                    user_id_sms = bk_row['user_id'] if bk_row else None
                if user_id_sms:
                    notification_service.notify_user(
                        user_id_sms,
                        "Payment Confirmed",
                        f"Payment proof received for booking #{booking_id}. Amount: PHP {float(amount or 0)}.",
                        'payment_confirmed'
                    )
                customer_name = details_dict.get('full_name', 'Customer')
                notification_service.notify_admins_inapp(
                    "Payment Proof Uploaded",
                    f"Payment proof uploaded for booking #{booking_id} by {customer_name}. Amount: PHP {float(amount or 0)}.",
                    'admin_payment_proof',
                    type='admin_payment_proof',
                    booking_id=booking_id
                )
            except Exception as notif_err:
                print(f"ERROR SENDING PAYMENT NOTIFICATION: {notif_err}")

            return jsonify({

                "message": "Payment successful",

                "receipt": {

                    "id": details_dict['id'],

                    "amount": float(details_dict['total_price']),

                    "brand": details_dict['brand'],

                    "model": details_dict['model'],

                    "start_date": str(details_dict['start_date']),

                    "end_date": str(details_dict['end_date']),

                    "reference_number": details_dict['reference_number'],

                    "method": details_dict['method'],

                    "date": datetime.now().strftime("%Y-%m-%d"),

                    "time": datetime.now().strftime("%I:%M %p")

                }

            }), 201

        

        commit_db()
        # Send in-app notification after successful commit
        try:
            user_id_sms = details_dict.get('user_id') or (booking_row['user_id'] if booking_row else None)
            if not user_id_sms:
                cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
                bk_row = cur.fetchone()
                user_id_sms = bk_row['user_id'] if bk_row else None
            if user_id_sms:
                notification_service.notify_user(
                    user_id_sms,
                    "Payment Confirmed",
                    f"Payment proof received for booking #{booking_id}. Amount: PHP {float(amount or 0)}.",
                    'payment_confirmed'
                )
            customer_name = details_dict.get('full_name', 'Customer')
            notification_service.notify_admins_inapp(
                "Payment Proof Uploaded",
                f"Payment proof uploaded for booking #{booking_id} by {customer_name}. Amount: PHP {float(amount or 0)}.",
                'admin_payment_proof',
                type='payment',
                booking_id=booking_id
            )
        except Exception as notif_err:
            print(f"ERROR SENDING PAYMENT NOTIFICATION: {notif_err}")
        return jsonify({"message": "Payment successful"}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/user-bookings', methods=['GET'])
@app.route('/api/user-bookings', methods=['GET'])
def user_bookings():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id is required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        try:
            from routers.paymongo_routes import check_and_update_unpaid_paymongo_bookings
            check_and_update_unpaid_paymongo_bookings(user_id)
        except Exception as pm_err:
            print(f"Auto status check error: {pm_err}")

        cur = get_cursor()

        # Fetch bookings with vehicle info and license/emergency contact details
        query = """
            SELECT b.id, b.user_id, b.vehicle_id, b.start_date, b.end_date,
                   b.start_time, b.end_time,
                   b.service_type, b.delivery_fee,
                   b.pickup_location, b.dispatch_location, b.rental_type, b.addons, b.insurance_type, b.insurance_price,
                   b.driver_fee, b.driver_ot_hours, b.driver_ot_rate, b.driver_ot_amount,
                   b.driver_ot_collection_method, b.driver_ot_notes,
                   b.base_price, b.addon_price, b.total_price, b.status, b.payment_status,
                   b.payment_type, b.amount_paid,
                   CASE WHEN b.status IN ('Cancelled', 'Rejected') THEN 0.00 ELSE b.balance_amount END AS balance_amount,
                   COALESCE((SELECT p.method FROM payments p WHERE p.booking_id = b.id ORDER BY p.id DESC LIMIT 1), b.payment_method) AS payment_method,
                   (SELECT p.reference_number FROM payments p WHERE p.booking_id = b.id ORDER BY p.id DESC LIMIT 1) AS reference_number,
                   b.applied_coupon_id, b.discount_amount, b.points_redeemed, b.points_earned,
                   b.cancellation_reason, b.cancelled_by,
                   COALESCE(b.refund_amount, 0) AS refund_amount,
                   b.refund_method, b.refund_ref, b.refund_note,
                   b.refund_channel, b.refund_account_name, b.refund_account_number,
                   CAST(b.refunded_at AS TEXT) AS refunded_at,
                   b.refund_proof_url,
                   b.is_conflict_affected,
                   b.conflict_id,
                   EXISTS (SELECT 1 FROM reviews r WHERE r.booking_id = b.id) AS is_reviewed,
                   b.paymongo_link_id,
                   TO_CHAR(b.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS created_at,
                   v.brand, v.model, v.plate_number, v.vehicle_image, v.daily_rate, v.color, v.transmission, v.fuel_type, v.seats,
                   COALESCE(ld.full_name, u.full_name) AS license_full_name,
                   COALESCE(ld.license_number, u.license_number) AS license_number,
                   COALESCE(CAST(ld.expiry_date AS TEXT), CAST(u.license_expiry AS TEXT)) AS license_expiry,
                   CAST(ld.date_of_birth AS TEXT) AS date_of_birth,
                   ld.license_front_url, ld.license_back_url,
                   ld.emergency_contact_name, ld.emergency_contact_phone,
                   ld.emergency_contact_relationship
            FROM bookings b
            LEFT JOIN vehicles v ON b.vehicle_id = v.id
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN license_details ld ON b.user_id = ld.user_id
            WHERE b.user_id = %s
            ORDER BY b.id DESC
        """

        cur.execute(query, (user_id,))

        data = cur.fetchall()

        bookings_list = [dict(row) for row in data]

        return jsonify(bookings_list), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/profile', methods=['GET'])
@app.route('/api/profile', methods=['GET'])
def profile():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id is required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("SELECT id, full_name, email, phone, COALESCE(license_image_url, license_image) as license_image, COALESCE(license_image_url, license_image) as license_image_url, profile_picture, is_verified, force_logout_at FROM users WHERE id=%s", (user_id,))

        user = cur.fetchone()

        

        if user:

            return jsonify(dict(user)), 200

        else:

            return jsonify({"error": "User not found"}), 404

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/user/change-password', methods=['POST'])
@app.route('/api/user/change-password', methods=['POST'])
def user_change_password():
    try:
        data = request.get_json() or {}
        user_id = data.get('user_id')
        current_password = data.get('current_password')
        new_password = data.get('new_password')

        if not user_id or not new_password:
            return jsonify({'error': 'Missing required fields.'}), 400

        ok_pw, err_pw = validate_password_complexity(new_password)
        if not ok_pw:
            return jsonify({'error': err_pw}), 400

        cur = get_cursor()
        cur.execute("SELECT id, password FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        if not user:
            return jsonify({'error': 'User not found.'}), 404

        stored_password = user['password'] or ''

        # If they already have a password set, require them to provide the correct current password
        if stored_password:
            if not current_password:
                return jsonify({'error': 'Current password is required to change password.'}), 400
            
            pw_ok = False
            try:
                pw_ok = bcrypt.checkpw(current_password.encode('utf-8'), stored_password.encode('utf-8'))
            except Exception:
                pw_ok = (stored_password == current_password)
            
            if not pw_ok:
                return jsonify({'error': 'Incorrect current password.'}), 400

        hashed_pw = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        cur.execute("UPDATE users SET password = %s WHERE id = %s", (hashed_pw, user_id))
        commit_db()

        return jsonify({'message': 'Password updated successfully!'}), 200
    except Exception as e:
        print(f"Error updating password: {e}")
        return jsonify({'error': 'Internal server error occurred.'}), 500
    finally:
        if 'cur' in locals():
            cur.close()

@app.route('/update-profile', methods=['POST'])
@app.route('/api/update-profile', methods=['POST'])
def update_profile():
    try:
        user_id = request.form.get('user_id')
        if not user_id:
            return jsonify({'error': 'User ID is required.'}), 400

        cur = get_cursor()

        first_name = request.form.get('first_name')
        middle_name = request.form.get('middle_name', '')
        last_name = request.form.get('last_name')
        phone = request.form.get('phone')

        # If name/phone are missing (e.g. direct selfie upload), pull existing user data
        if not first_name or not last_name or not phone:
            cur.execute("SELECT first_name, middle_name, last_name, phone FROM users WHERE id=%s", (user_id,))
            u_row = cur.fetchone()
            if not u_row:
                return jsonify({'error': 'User not found.'}), 404
            first_name = first_name or u_row.get('first_name') or ''
            middle_name = middle_name or u_row.get('middle_name') or ''
            last_name = last_name or u_row.get('last_name') or ''
            phone = phone or u_row.get('phone') or ''

        ok_fn, err_fn, first_name = _validate_person_name_py(first_name, "First name", required=True)
        if not ok_fn:
            return jsonify({'error': err_fn}), 400

        if middle_name and middle_name.strip():
            ok_mn, err_mn, middle_name = _validate_person_name_py(middle_name, "Middle name", required=False, is_middle=True)
            if not ok_mn:
                return jsonify({'error': err_mn}), 400
        else:
            middle_name = ''

        ok_ln, err_ln, last_name = _validate_person_name_py(last_name, "Last name", required=True)
        if not ok_ln:
            return jsonify({'error': err_ln}), 400

        if first_name.lower() == last_name.lower():
            return jsonify({'error': 'First name and Last name cannot be identical.'}), 400

        ok_ph, err_ph, phone = _validate_phone_ph_py(phone, "Phone number")
        if not ok_ph:
            return jsonify({'error': err_ph}), 400

        public_url = None
        if 'profile_picture' in request.files:
            file = request.files['profile_picture']
            _img_err = reject_non_image(file, 'profile_picture')
            if _img_err: return _img_err

            if file.filename != '':
                import time
                ts = int(time.time())
                ext = 'jpg'
                if file.filename and '.' in file.filename:
                    ext = file.filename.rsplit('.', 1)[-1].lower()
                    if ext not in ['jpg', 'jpeg', 'png', 'webp']:
                        ext = 'jpg'
                filename = secure_filename(f"profile_{user_id}_{ts}.{ext}")

                # Convert FileStorage to bytes for Supabase
                file_content = file.read()

                # Upload to Supabase Storage
                bucket_name = "uploads"
                path_on_supa = f"avatars/{filename}"

                try:
                    # Upload file (upsert=True allows replacing if it already exists)
                    supabase.storage.from_(bucket_name).upload(
                        path=path_on_supa,
                        file=file_content,
                        file_options={"content-type": file.content_type, "upsert": "true"}
                    )

                    # Get Public URL
                    public_url = supabase.storage.from_(bucket_name).get_public_url(path_on_supa)
                    cur.execute("UPDATE users SET profile_picture=%s WHERE id=%s", (public_url, user_id))

                except Exception as storage_err:
                    print(f"STORAGE ERROR: {str(storage_err)}")
                    # Fallback to local filename just in case, or handle error
                    raise storage_err

        cur.execute("UPDATE users SET first_name=%s, middle_name=%s, last_name=%s, phone=%s WHERE id=%s", (first_name, middle_name, last_name, phone, user_id))

        # Update email if provided and not taken by another user
        new_email = request.form.get('email', '').strip().lower()
        if new_email:
            ok_em, err_em = validate_registration_email(new_email)
            if not ok_em:
                return jsonify({"error": err_em}), 400
            cur.execute("SELECT id FROM users WHERE email=%s AND id != %s", (new_email, user_id))
            existing = cur.fetchone()
            if existing:
                return jsonify({"error": "This email is already used by another account."}), 409
            cur.execute("UPDATE users SET email=%s WHERE id=%s", (new_email, user_id))

        commit_db()

        return jsonify({
            "message": "Profile updated",
            "profile_picture": public_url
        }), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()





@app.route('/toggle-favorite', methods=['POST'])
@app.route('/api/toggle-favorite', methods=['POST'])
def toggle_favorite():

    data = request.json

    user_id = data.get('user_id')

    vehicle_id = data.get('vehicle_id')

    

    if not user_id or not vehicle_id:

        return jsonify({"error": "user_id and vehicle_id are required"}), 400

        

    try:

        cur = get_cursor()

        # Check if already exists

        cur.execute("SELECT * FROM favorites WHERE user_id = %s AND vehicle_id = %s", (user_id, vehicle_id))

        exists = cur.fetchone()

        

        if exists:

            cur.execute("DELETE FROM favorites WHERE user_id = %s AND vehicle_id = %s", (user_id, vehicle_id))

            message = "Removed from favorites"

            is_fav = False

        else:

            cur.execute("INSERT INTO favorites (user_id, vehicle_id) VALUES (%s, %s)", (user_id, vehicle_id))

            message = "Added to favorites"

            is_fav = True

            

        commit_db()

        return jsonify({"message": message, "is_favorite": is_fav}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/favorites', methods=['GET'])
@app.route('/api/favorites', methods=['GET'])
def get_favorites():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id is required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("""

            SELECT v.* FROM vehicles v

            JOIN favorites f ON v.id = f.vehicle_id

            WHERE f.user_id = %s

        """, (user_id,))

        vehicles = cur.fetchall()

        column_names = [desc[0] for desc in cur.description]

        result = [dict(zip(column_names, v)) for v in vehicles]

        return jsonify(result), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/review', methods=['POST'])
@app.route('/api/review', methods=['POST'])
def add_review():
    data = request.json or {}
    user_id = data.get('user_id')
    vehicle_id = data.get('vehicle_id')
    rating = data.get('rating')
    comment = (data.get('comment') or '').strip()
    booking_id = data.get('booking_id')

    if not user_id or not rating:
        return jsonify({"error": "user_id and rating are required"}), 400
    if comment and len(comment) > 300:
        return jsonify({"error": "Review comment cannot exceed 300 characters"}), 400

    try:
        rating = int(rating)
        if rating < 1 or rating > 5:
            return jsonify({"error": "Rating must be between 1 and 5 stars"}), 400
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid rating format"}), 400

    try:
        cur = get_cursor()

        # If booking_id provided, find vehicle_id if not present & check if already reviewed
        if booking_id:
            try:
                booking_id = int(booking_id)
            except (ValueError, TypeError):
                booking_id = None

        if booking_id:
            cur.execute("SELECT id, vehicle_id FROM bookings WHERE id = %s", (booking_id,))
            b_row = cur.fetchone()
            if b_row and not vehicle_id:
                vehicle_id = b_row['vehicle_id']

            cur.execute("SELECT review_id FROM reviews WHERE booking_id = %s", (booking_id,))
            if cur.fetchone():
                return jsonify({"success": True, "message": "Feedback already submitted for this booking.", "already_reviewed": True}), 200

        cur.execute("""
            INSERT INTO reviews (user_id, vehicle_id, rating, comment, booking_id, created_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
        """, (user_id, vehicle_id, rating, comment, booking_id))

        commit_db()
        return jsonify({"success": True, "message": "Thank you! Your feedback has been recorded."}), 201

    except Exception as e:
        print(f"[Review] Error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/user/unreviewed-booking/<int:user_id>', methods=['GET'])
@app.route('/api/user/unreviewed-booking/<int:user_id>', methods=['GET'])
def get_unreviewed_booking(user_id):
    try:
        cur = get_cursor()
        # Find Completed bookings completed starting from now (2026-09-05 onwards)
        # Previous/past completed bookings before this are NOT mandatory
        cur.execute("""
            SELECT b.id, b.vehicle_id, b.start_date, b.end_date, b.status, b.total_price,
                   v.brand, v.model, v.year_model, v.vehicle_image
            FROM bookings b
            LEFT JOIN vehicles v ON b.vehicle_id = v.id
            WHERE b.user_id = %s
              AND b.status = 'Completed'
              AND (
                  b.completed_at >= '2026-09-05 00:00:00'
                  OR (b.completed_at IS NULL AND b.end_date >= '2026-09-05')
              )
              AND b.id NOT IN (
                  SELECT booking_id FROM reviews WHERE booking_id IS NOT NULL AND user_id = %s
              )
            ORDER BY b.end_date DESC
            LIMIT 1
        """, (user_id, user_id))
        row = cur.fetchone()
        if row:
            v_name = f"{row.get('brand', '')} {row.get('model', '')}".strip() or 'Vehicle'
            return jsonify({
                "has_unreviewed": True,
                "booking": {
                    "id": row['id'],
                    "vehicle_id": row['vehicle_id'],
                    "vehicle_name": v_name,
                    "brand": row.get('brand'),
                    "model": row.get('model'),
                    "year_model": row.get('year_model'),
                    "image_url": row.get('vehicle_image'),
                    "start_date": str(row['start_date']) if row.get('start_date') else None,
                    "end_date": str(row['end_date']) if row.get('end_date') else None
                }
            }), 200
        else:
            return jsonify({"has_unreviewed": False, "booking": None}), 200
    except Exception as e:
        print(f"[UnreviewedBooking] Error: {e}")
        return jsonify({"error": str(e), "has_unreviewed": False}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/reviews/company', methods=['GET'])
@app.route('/api/reviews/company', methods=['GET'])
def get_company_reviews():
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT r.review_id, r.user_id, r.vehicle_id, r.rating, r.comment, r.created_at, r.booking_id,
                   u.full_name, u.profile_picture,
                   v.brand, v.model, v.year_model
            FROM reviews r
            LEFT JOIN users u ON r.user_id = u.id
            LEFT JOIN vehicles v ON r.vehicle_id = v.id
            ORDER BY r.created_at DESC
        """)
        rows = cur.fetchall() or []

        total = len(rows)
        breakdown = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        total_rating_sum = 0
        review_list = []

        for r in rows:
            rating_val = int(r.get('rating') or 5)
            if rating_val in breakdown:
                breakdown[rating_val] += 1
            total_rating_sum += rating_val

            created_str = r['created_at'].strftime('%b %d, %Y') if r.get('created_at') else ''
            v_name = f"{r.get('brand') or ''} {r.get('model') or ''}".strip() or 'Autoride Fleet'

            review_list.append({
                "id": r.get('review_id') or r.get('id'),
                "user_id": r.get('user_id'),
                "full_name": r.get('full_name') or 'Verified Renter',
                "profile_picture": r.get('profile_picture'),
                "rating": rating_val,
                "comment": r.get('comment') or '',
                "vehicle_name": v_name,
                "created_at": created_str,
                "booking_id": r.get('booking_id')
            })

        avg_rating = round(total_rating_sum / total, 1) if total > 0 else 5.0

        return jsonify({
            "success": True,
            "average_rating": avg_rating,
            "total_reviews": total,
            "rating_breakdown": breakdown,
            "reviews": review_list
        }), 200

    except Exception as e:
        print(f"[CompanyReviews] Error: {e}")
        return jsonify({"error": str(e), "reviews": [], "total_reviews": 0, "average_rating": 5.0}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/reviews/<int:vehicle_id>', methods=['GET'])
@app.route('/api/reviews/<int:vehicle_id>', methods=['GET'])
def get_reviews(vehicle_id):

    try:

        cur = get_cursor()

        cur.execute("""

            SELECT r.*, u.full_name, u.profile_picture 

            FROM reviews r

            JOIN users u ON r.user_id = u.id

            WHERE r.vehicle_id = %s

            ORDER BY r.created_at DESC

        """, (vehicle_id,))

        reviews = cur.fetchall()

        column_names = [desc[0] for desc in cur.description]

        result = [dict(zip(column_names, r)) for r in reviews]

        return jsonify(result), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/saved-payment', methods=['POST'])
@app.route('/api/saved-payment', methods=['POST'])
def save_payment():

    data = request.json

    user_id = data.get('user_id')

    card_type = data.get('card_type')

    last_four = data.get('last_four')

    provider = data.get('provider')

    

    if not all([user_id, card_type, last_four, provider]):

        return jsonify({"error": "Missing payment details"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    card_type = str(card_type).strip()[:30]
    last_four = str(last_four).strip()[:4]
    provider = str(provider).strip()[:50]

    try:

        cur = get_cursor()

        cur.execute("""

            INSERT INTO saved_payments (user_id, card_type, last_four, provider)

            VALUES (%s, %s, %s, %s)

        """, (user_id, card_type, last_four, provider))

        commit_db()

        return jsonify({"message": "Payment method saved"}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/saved-payments', methods=['GET'])
@app.route('/api/saved-payments', methods=['GET'])
def get_saved_payments():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id is required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("SELECT * FROM saved_payments WHERE user_id = %s", (user_id,))

        payments = cur.fetchall()

        column_names = [desc[0] for desc in cur.description]

        result = [dict(zip(column_names, p)) for p in payments]

        return jsonify(result), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/modify-booking', methods=['POST'])
@app.route('/api/modify-booking', methods=['POST'])
@app.route('/api/extend-booking', methods=['POST'])
def modify_booking():
    data = request.json or {}
    booking_id = data.get('booking_id')
    new_start = data.get('start_date')
    new_end = data.get('end_date')
    new_start_time = data.get('start_time')
    new_end_time = data.get('end_time')
    preview = data.get('preview', False)

    if not booking_id:
        return jsonify({"error": "booking_id is required"}), 400

    try:
        cur = get_cursor()

        # Fetch current booking details first
        cur.execute("""
            SELECT b.id, b.total_price, v.daily_rate, b.status, b.amount_paid, b.payment_status,
                   b.addon_price, b.insurance_price, b.start_date AS old_start, b.end_date AS old_end,
                   b.start_time AS old_start_time, b.end_time AS old_end_time, b.vehicle_id, b.user_id
            FROM bookings b 
            JOIN vehicles v ON b.vehicle_id = v.id 
            WHERE b.id = %s
        """, (booking_id,))
        bk = cur.fetchone()

        if not bk:
            return jsonify({"error": "Booking not found"}), 404

        allowed_statuses = ['Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing']
        if bk['status'] not in allowed_statuses:
            return jsonify({"error": f"Booking with status '{bk['status']}' cannot be modified."}), 400

        is_ongoing = bk['status'] in ['Picked Up', 'Ongoing']

        # Determine start date & time (editable for all bookings including ongoing)
        if not new_start:
            new_start = str(bk['old_start']).split(' ')[0]
        if not new_start_time:
            new_start_time = str(bk.get('old_start_time') or '06:00').strip()[:5]

        # Determine end date & time
        if not new_end:
            new_end = str(bk['old_end']).split(' ')[0]
        if not new_end_time:
            new_end_time = str(bk.get('old_end_time') or '06:00').strip()[:5]

        # Format and validate datetime
        from datetime import datetime as _dt
        try:
            s_dt = _dt.strptime(f"{str(new_start)[:10]} {new_start_time[:5]}", '%Y-%m-%d %H:%M')
            e_dt = _dt.strptime(f"{str(new_end)[:10]} {new_end_time[:5]}", '%Y-%m-%d %H:%M')
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid date or time format. Use YYYY-MM-DD and HH:MM."}), 400

        if e_dt <= s_dt:
            return jsonify({"error": "Return date and time must be after pickup date and time."}), 400

        # Allow flexible extension or schedule reduction (cut rental) as long as return is after pickup

        # Duration in days calculation
        diff_seconds = (e_dt - s_dt).total_seconds()
        if diff_seconds <= 86400:
            new_days = 1
        else:
            excess_hours = (diff_seconds % 86400) / 3600.0
            base_days = int(diff_seconds // 86400)
            new_days = base_days + (1 if excess_hours > 2.0 else 0)
            new_days = max(1, new_days)

        # ── Booking duration limit check ──
        cur.execute("SELECT value FROM settings WHERE key = 'max_booking_duration_days'")
        mb_row = cur.fetchone()
        max_days = int(mb_row['value']) if mb_row and mb_row['value'] else 730
        if new_days > max_days:
            return jsonify({
                "error": f"Booking duration ({new_days} days) exceeds the maximum allowed limit of {max_days} days."
            }), 400

        # Check for blackout dates
        cur.execute("""
            SELECT id, reason, affected_vehicles 
            FROM blackout_dates 
            WHERE start_date <= %s AND end_date >= %s
        """, (str(new_end)[:10], str(new_start)[:10]))
        blackouts = cur.fetchall()
        for b in blackouts:
            if not b.get('affected_vehicles') or b['affected_vehicles'] == 'all':
                return jsonify({
                    "error": f"Cannot change schedule - Blackout Date Conflict: {b['reason']}"
                }), 409
            affected = [v.strip() for v in b['affected_vehicles'].split(',')]
            bk_vehicle_id = str(bk['vehicle_id'])
            if bk_vehicle_id in affected:
                return jsonify({
                    "error": f"Cannot change schedule - Blackout Date Conflict: {b['reason']}"
                }), 409

        # ── Overlap guard for modification: check no other booking occupies the new dates/times ──
        cur.execute("""
            SELECT b.id, b.start_date, b.end_date, b.start_time, b.end_time, b.status,
                   (b.end_date + INTERVAL '1 day')::date AS next_available
            FROM bookings b
            WHERE b.vehicle_id = %s
              AND b.id != %s
              AND b.status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
              AND (
                  (b.start_date < %s OR (b.start_date = %s AND COALESCE(b.start_time, '00:00') < %s))
                  AND
                  (b.end_date > %s OR (b.end_date = %s AND COALESCE(b.end_time, '23:59') > %s))
              )
            ORDER BY b.start_date ASC
            LIMIT 1
        """, (bk['vehicle_id'], booking_id, str(new_end)[:10], str(new_end)[:10], new_end_time, str(new_start)[:10], str(new_start)[:10], new_start_time))

        mod_overlap = cur.fetchone()
        if mod_overlap:
            o = dict(mod_overlap)
            return jsonify({
                "error": "Cannot change schedule – vehicle is occupied by booking #{id} from {start} {stime} to {end} {etime} (status: {status}). Next available from {next}.".format(
                    id=o['id'],
                    start=str(o['start_date']), stime=str(o.get('start_time') or '06:00')[:5],
                    end=str(o['end_date']), etime=str(o.get('end_time') or '06:00')[:5],
                    status=o['status'], next=str(o['next_available']))
            }), 409

        rate = float(bk['daily_rate'])

        # Calculate old days to find out daily rate of addons and insurance
        od1 = _dt.strptime(str(bk['old_start']).split(' ')[0], "%Y-%m-%d")
        od2 = _dt.strptime(str(bk['old_end']).split(' ')[0], "%Y-%m-%d")
        old_days = max(1, (od2 - od1).days)

        daily_addon = float(bk['addon_price'] or 0) / old_days if old_days > 0 else 0
        daily_insurance = float(bk['insurance_price'] or 0) / old_days if old_days > 0 else 0

        new_addon_price = daily_addon * new_days
        new_insurance_price = daily_insurance * new_days
        new_base_price = rate * new_days

        new_total = new_base_price + new_addon_price + new_insurance_price

        # Check for long term discount in settings table
        cur.execute("SELECT value FROM settings WHERE key = 'long_term_discount_days'")
        row = cur.fetchone()
        lt_days = int(row['value']) if row and row['value'] else 7
        
        cur.execute("SELECT value FROM settings WHERE key = 'long_term_discount_percent'")
        row = cur.fetchone()
        lt_pct = int(row['value']) if row and row['value'] else 10
        
        discount = 0.0
        if new_days >= lt_days:
            discount = new_base_price * (lt_pct / 100.0)

        new_total -= discount

        amount_paid = float(bk['amount_paid'] or 0)
        new_balance = max(0.0, new_total - amount_paid)
        
        new_payment_status = bk['payment_status']
        if new_balance > 0:
            if amount_paid > 0:
                new_payment_status = 'Partially Paid'
            else:
                new_payment_status = 'Unpaid'
        elif new_balance <= 0:
            new_payment_status = 'Paid'
            new_balance = 0.0

        if preview:
            return jsonify({
                "new_total": float(f"{new_total:.2f}"),
                "new_days": new_days,
                "new_balance": float(f"{new_balance:.2f}"),
                "new_base_price": float(f"{new_base_price:.2f}"),
                "new_addon_price": float(f"{new_addon_price:.2f}"),
                "new_insurance_price": float(f"{new_insurance_price:.2f}"),
                "discount": float(f"{discount:.2f}"),
                "daily_rate": rate
            }), 200

        cur.execute("""
            UPDATE bookings 
            SET start_date = %s, end_date = %s, start_time = %s, end_time = %s,
                total_price = %s, base_price = %s, 
                addon_price = %s, insurance_price = %s, discount_amount = %s,
                balance_amount = %s, payment_status = %s
            WHERE id = %s
        """, (str(new_start)[:10], str(new_end)[:10], new_start_time, new_end_time,
              new_total, new_base_price, new_addon_price, 
              new_insurance_price, discount, new_balance, new_payment_status, booking_id))

        commit_db()

        # Send in-app notification to customer
        try:
            user_id = bk.get('user_id')
            if user_id:
                from notifications import notification_service
                action_text = "extended" if is_ongoing else "updated"
                notification_service.notify_user(
                    user_id,
                    f"Booking Schedule {action_text.capitalize()}",
                    f"Your booking #{booking_id} schedule has been {action_text}: {new_start} {new_start_time} to {new_end} {new_end_time}. Total: PHP {round(new_total, 2)}.",
                    'booking_modified'
                )
        except Exception as notif_err:
            print(f"ERROR SENDING MODIFY BOOKING NOTIFICATION: {notif_err}")

        return jsonify({
            "message": f"Booking schedule successfully {'extended' if is_ongoing else 'modified'}",
            "new_total": float(f"{new_total:.2f}"),
            "new_balance": float(f"{new_balance:.2f}"),
            "new_days": new_days,
            "start_date": str(new_start)[:10],
            "end_date": str(new_end)[:10],
            "start_time": new_start_time,
            "end_time": new_end_time
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

    finally:
        if 'cur' in locals():
            cur.close()





@app.route('/split-bill/request', methods=['POST'])
@app.route('/api/split-bill/request', methods=['POST'])
def request_split_bill():

    data = request.json

    booking_id = data.get('booking_id')

    partner_email = data.get('partner_email')

    amount = data.get('amount')

    

    if not all([booking_id, partner_email, amount]):

        return jsonify({"error": "Missing split bill details"}), 400

        

    try:

        cur = get_cursor()

        

        # Check if partner exists

        cur.execute("SELECT id FROM users WHERE email=%s", (partner_email,))

        if not cur.fetchone():

             return jsonify({"error": "Partner email not found in our system."}), 404



        cur.execute("""

            INSERT INTO split_payments (booking_id, partner_email, amount, status)

            VALUES (%s, %s, %s, 'Pending')

        """, (booking_id, partner_email, amount))

        

        cur.execute("UPDATE bookings SET split_status = 'Pending Split', split_with_email = %s WHERE id = %s", (partner_email, booking_id))

        commit_db()

        # Send SMS to partner with split request details
        try:
            # Look up partner user_id by email
            cur.execute("SELECT id FROM users WHERE email = %s", (partner_email,))
            partner_row = cur.fetchone()
            # Look up initiator name from the booking
            cur.execute(
                "SELECT u.full_name FROM bookings b JOIN users u ON b.user_id = u.id WHERE b.id = %s",
                (booking_id,)
            )
            initiator_row = cur.fetchone()
            initiator_name = initiator_row['full_name'] if initiator_row else 'A user'
            if partner_row:
                notification_service.notify_user(
                    partner_row['id'],
                    "Split Payment Request",
                    f"{initiator_name} has requested a split payment for booking #{booking_id}. Your share: PHP {float(amount)}.",
                    'split_request'
                )
        except Exception as notif_err:
            print(f"ERROR SENDING SPLIT REQUEST NOTIFICATION: {notif_err}")

        return jsonify({"message": "Split bill request sent successfully."}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/split-bills', methods=['GET'])
@app.route('/api/split-bills', methods=['GET'])
def get_split_bills():

    user_email = request.args.get('email')

    if not user_email:

        return jsonify({"error": "email is required"}), 400

        

    try:

        cur = get_cursor()

        query = """

            SELECT sp.id as split_id, sp.amount, sp.status, 

                   b.id as booking_id, b.start_date, b.end_date, 

                   v.brand, v.model, u.full_name as initiator_name

            FROM split_payments sp

            JOIN bookings b ON sp.booking_id = b.id

            JOIN vehicles v ON b.vehicle_id = v.id

            JOIN users u ON b.user_id = u.id

            WHERE sp.partner_email = %s

        """

        cur.execute(query, (user_email,))

        data = cur.fetchall()

        

        splits = [dict(row) for row in data]

        return jsonify(splits), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/split-bill/pay', methods=['POST'])
@app.route('/api/split-bill/pay', methods=['POST'])
def pay_split_bill():

    data = request.json

    split_id = data.get('split_id')

    

    if not split_id:

         return jsonify({"error": "split_id required"}), 400

         

    try:

        cur = get_cursor()

        # Mark split as paid

        cur.execute("UPDATE split_payments SET status = 'Paid' WHERE id = %s", (split_id,))

        

        # Check if all splits for this booking are paid

        cur.execute("SELECT booking_id FROM split_payments WHERE id = %s", (split_id,))

        b_id = cur.fetchone()

        if b_id:

             cur.execute("UPDATE bookings SET split_status = 'Completed Split' WHERE id = %s", (b_id['booking_id'],))

             

        commit_db()

        # Send SMS to booking initiator about the split payment
        try:
            if b_id:
                # Fetch amount paid and booking initiator user_id
                cur.execute(
                    "SELECT amount FROM split_payments WHERE id = %s",
                    (split_id,)
                )
                sp_row = cur.fetchone()
                cur.execute(
                    "SELECT user_id FROM bookings WHERE id = %s",
                    (b_id['booking_id'],)
                )
                bk_row = cur.fetchone()
                if sp_row and bk_row:
                    notification_service.notify_user(
                        bk_row['user_id'],
                        "Split Payment Received",
                        f"Your split payment partner has paid PHP {float(sp_row['amount'])} for booking #{b_id['booking_id']}.",
                        'split_paid'
                    )
        except Exception as notif_err:
            print(f"ERROR SENDING SPLIT PAID NOTIFICATION: {notif_err}")

        return jsonify({"message": "Split bill paid successfully."}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



# ==================== ADMIN BOOKING MANAGEMENT ====================



@app.route('/bookings', methods=['GET'])
@app.route('/admin/bookings', methods=['GET'])
@app.route('/api/bookings', methods=['GET'])
@app.route('/api/admin/bookings', methods=['GET'])
def get_all_bookings():


    """Get all bookings with customer, vehicle, and driver info for admin panel."""

    admin_id = request.args.get('admin_id')
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None

    try:

        try:
            from routers.paymongo_routes import check_and_update_unpaid_paymongo_bookings
            check_and_update_unpaid_paymongo_bookings()
        except Exception as pm_err:
            print(f"Auto status check error for admin: {pm_err}")

        cur = get_cursor()

        

        # Determine location filter

        location_filter = None

        if admin_id:

            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (admin_id,))

            admin = cur.fetchone()

            if admin and admin['role'] == 'admin' and admin['assigned_location']:

                location_filter = admin['assigned_location']



        query = """

            SELECT b.id, b.user_id, COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name, u.email AS customer_email,
                   COALESCE(u.phone, b.customer_phone, '') AS customer_phone,
                   COALESCE(NULLIF(TRIM(b.customer_address), ''), NULLIF(TRIM(ld.address), ''), NULLIF(TRIM(ld.issuing_country_state), ''), NULLIF(TRIM(CONCAT_WS(', ', NULLIF(u.barangay, ''), NULLIF(u.municipality, ''), NULLIF(u.province, ''))), ''), 'N/A') AS customer_address,

                   CONCAT(v.brand, ' ', v.model, ' (', v.plate_number, ')') AS car,
                   v.plate_number,

                   b.start_date, b.end_date, b.total_price, b.status,

                   b.payment_status, b.base_price, b.addon_price, b.insurance_price,
                   b.insurance_type, b.discount_amount, b.payment_type,
                   b.amount_paid, b.balance_amount,
                   b.driver_fee, b.driver_ot_hours, b.driver_ot_rate, b.driver_ot_amount,
                   b.driver_ot_collection_method, b.driver_ot_notes,

                   b.pickup_location, b.dispatch_location, b.rental_type, b.addons,
                   b.start_time, b.end_time,

                   b.driver_id, d.full_name AS driver_name,

                   COALESCE(pm.method, b.payment_method) AS payment_method, pm.reference_number,
                   TO_CHAR(b.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS created_at,

                   b.refund_amount, b.refund_channel, b.refund_account_name, b.refund_account_number,
                   b.refund_proof_url, b.refund_ref, b.refunded_at,

                   COALESCE(ld.full_name, u.full_name) AS license_full_name,
                   COALESCE(ld.license_number, u.license_number) AS license_number,
                   COALESCE(CAST(ld.expiry_date AS TEXT), CAST(u.license_expiry AS TEXT)) AS license_expiry,
                   ld.license_class,
                   ld.license_front_url,
                   ld.license_back_url,
                   COALESCE(ld.emergency_contact_name, b.emergency_name, '') AS emergency_contact_name,
                   COALESCE(ld.emergency_contact_phone, b.emergency_phone, '') AS emergency_contact_phone,
                   COALESCE(ld.emergency_contact_relationship, b.emergency_rel, '') AS emergency_contact_relationship,
                   COALESCE(b.is_archived, FALSE) AS is_archived,
                   CAST(b.archived_at AS TEXT) AS archived_at,
                   b.archived_by,
                   b.archive_reason

            FROM bookings b

            LEFT JOIN users u ON b.user_id = u.user_id

            LEFT JOIN vehicles v ON b.vehicle_id = v.vehicle_id


            LEFT JOIN drivers d ON b.driver_id = d.id

            LEFT JOIN license_details ld ON b.user_id = ld.user_id

            LEFT JOIN (
                SELECT booking_id, method, reference_number
                FROM payments
                WHERE id IN (SELECT MAX(id) FROM payments GROUP BY booking_id)
            ) pm ON pm.booking_id = b.id

        """

        where_clauses = []
        params = []

        include_archived = request.args.get('include_archived', 'false').lower() == 'true'
        archived_only = request.args.get('archived_only', 'false').lower() == 'true'

        if archived_only:
            where_clauses.append("COALESCE(b.is_archived, FALSE) = TRUE")
        elif not include_archived:
            where_clauses.append("COALESCE(b.is_archived, FALSE) = FALSE")

        if location_filter:
            where_clauses.append("b.pickup_location = %s")
            params.append(location_filter)

        if where_clauses:
            query += " WHERE " + " AND ".join(where_clauses)

        query += " ORDER BY b.id DESC"

        cur.execute(query, tuple(params))

        data = cur.fetchall()

        bookings = [dict(row) for row in data]

        return jsonify(bookings), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():
            cur.close()


@app.route('/admin/bookings/walkin', methods=['POST'])
@app.route('/api/admin/bookings/walkin', methods=['POST'])
def create_walkin_booking():
    """
    Creates an admin walk-in / manual booking.
    - If customer has no account, stores details under bookings without creating a user account (user_id = NULL).
    - If customer has an existing account, links booking to that user_id.
    - Allows same-day & real-time booking (e.g. current exact time like 8:40 PM).
    - No customer active-booking limits or advance lead-time constraints.
    - Records counter payment (Cash, GCash, etc.) in payments table if amount_paid > 0.
    """
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}
    try:
        vehicle_id = data.get('vehicle_id')
        if not vehicle_id:
            return jsonify({"error": "Vehicle is required"}), 400

        start_date = data.get('start_date')
        end_date = data.get('end_date')
        if not start_date or not end_date:
            return jsonify({"error": "Start date and end date are required"}), 400

        start_time = (data.get('start_time') or '08:00').strip()
        end_time = (data.get('end_time') or '08:00').strip()

        # Customer account linking vs pure walk-in
        is_existing_account = bool(data.get('is_existing_account'))
        user_id = data.get('user_id') if is_existing_account else None

        cur = get_cursor()

        customer_name = (data.get('customer_name') or '').strip().upper()[:100]
        customer_phone = (data.get('customer_phone') or '').strip()[:20]
        customer_address = (data.get('customer_address') or '').strip().upper()[:250]
        emergency_name = (data.get('emergency_name') or '').strip().upper()[:100]
        emergency_phone = (data.get('emergency_phone') or '').strip()[:20]
        emergency_rel = (data.get('emergency_rel') or '').strip()[:50]

        if user_id:
            cur.execute("""
                SELECT u.id, u.full_name, u.phone, u.barangay, u.municipality, u.province,
                       COALESCE(NULLIF(TRIM(ld.address), ''), NULLIF(TRIM(ld.issuing_country_state), '')) as license_address,
                       ld.emergency_contact_name, ld.emergency_contact_phone, ld.emergency_contact_relationship
                FROM users u
                LEFT JOIN license_details ld ON u.id = ld.user_id
                WHERE u.id = %s
            """, (user_id,))
            user_row = cur.fetchone()
            if user_row:
                if not customer_name:
                    customer_name = user_row.get('full_name') or 'Customer'
                if not customer_phone:
                    customer_phone = user_row.get('phone') or ''
                if not customer_address:
                    customer_address = user_row.get('license_address') or ''
                    if not customer_address:
                        addr_parts = [p for p in [user_row.get('barangay'), user_row.get('municipality'), user_row.get('province')] if p]
                        customer_address = ', '.join(addr_parts) if addr_parts else ''
                if not emergency_name and user_row.get('emergency_contact_name'):
                    emergency_name = user_row.get('emergency_contact_name')
                if not emergency_phone and user_row.get('emergency_contact_phone'):
                    emergency_phone = user_row.get('emergency_contact_phone')
                if not emergency_rel and user_row.get('emergency_contact_relationship'):
                    emergency_rel = user_row.get('emergency_contact_relationship')
            else:
                user_id = None

        if not customer_name:
            return jsonify({"error": "Customer name is required"}), 400
        if len(customer_name) > 100:
            return jsonify({"error": "Customer name cannot exceed 100 characters"}), 400
        if len(customer_phone) > 15:
            return jsonify({"error": "Customer phone cannot exceed 15 characters"}), 400
        if len(customer_address) > 250:
            return jsonify({"error": "Customer address cannot exceed 250 characters"}), 400
        if len(emergency_name) > 50:
            return jsonify({"error": "Emergency contact name cannot exceed 50 characters"}), 400
        if len(emergency_phone) > 15:
            return jsonify({"error": "Emergency contact phone cannot exceed 15 characters"}), 400
        if len(emergency_rel) > 30:
            return jsonify({"error": "Emergency relationship cannot exceed 30 characters"}), 400

        # Auto-register walk-in renter in users table so subsequent bookings can instantly search and pull info
        if not user_id and customer_name:
            try:
                import re as _re
                clean_phone_digits = _re.sub(r'[^0-9+]', '', customer_phone or '')
                matched_user = None
                if clean_phone_digits and len(clean_phone_digits) >= 7:
                    cur.execute("SELECT id FROM users WHERE phone = %s OR phone = %s LIMIT 1", (customer_phone, clean_phone_digits))
                    matched_user = cur.fetchone()

                if matched_user:
                    user_id = matched_user['id']
                else:
                    name_parts = customer_name.strip().split()
                    f_name = (name_parts[0] if name_parts else customer_name).upper()
                    l_name = (" ".join(name_parts[1:]) if len(name_parts) > 1 else "").upper()

                    clean_digits = _re.sub(r'[^0-9]', '', customer_phone or '')
                    if not clean_digits:
                        import time as _t
                        clean_digits = str(int(_t.time()))

                    base_walkin_email = f"walkin_{clean_digits}@autoride.internal"
                    cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(%s) LIMIT 1", (base_walkin_email,))
                    if cur.fetchone():
                        import time as _t
                        base_walkin_email = f"walkin_{clean_digits}_{int(_t.time())}@autoride.internal"

                    cur.execute("""
                        INSERT INTO users (
                            first_name, last_name, email, phone,
                            role, is_verified, is_frozen, auth_provider, created_at
                        ) VALUES (
                            %s, %s, %s, %s,
                            'user', 2, FALSE, 'admin_walkin', NOW()
                        ) RETURNING id
                    """, (f_name, l_name, base_walkin_email, customer_phone))
                    new_u = cur.fetchone()
                    if new_u:
                        user_id = new_u['id']

            except Exception as _reg_err:
                print(f"WARN auto-register walk-in renter: {_reg_err}")

        # Synchronize address & emergency contacts into license_details
        if user_id:
            try:
                cur.execute("SELECT user_id FROM license_details WHERE user_id = %s", (user_id,))
                ld_row = cur.fetchone()
                if ld_row:
                    cur.execute("""
                        UPDATE license_details SET
                            full_name = COALESCE(NULLIF(%s, ''), full_name),
                            address = COALESCE(NULLIF(%s, ''), address),
                            emergency_contact_name = COALESCE(NULLIF(%s, ''), emergency_contact_name),
                            emergency_contact_phone = COALESCE(NULLIF(%s, ''), emergency_contact_phone),
                            emergency_contact_relationship = COALESCE(NULLIF(%s, ''), emergency_contact_relationship),
                            updated_at = NOW()
                        WHERE user_id = %s
                    """, (customer_name, customer_address, emergency_name, emergency_phone, emergency_rel, user_id))
                else:
                    cur.execute("""
                        INSERT INTO license_details (
                            user_id, full_name, address,
                            emergency_contact_name, emergency_contact_phone, emergency_contact_relationship,
                            created_at, updated_at
                        ) VALUES (
                            %s, %s, %s,
                            %s, %s, %s,
                            NOW(), NOW()
                        )
                    """, (user_id, customer_name, customer_address, emergency_name, emergency_phone, emergency_rel))
            except Exception as _ld_err:
                print(f"WARN sync walk-in license_details: {_ld_err}")

        # Verify vehicle exists and is operational
        cur.execute("SELECT id, brand, model, plate_number, daily_rate, status FROM vehicles WHERE id = %s", (vehicle_id,))
        veh = cur.fetchone()
        if not veh:
            return jsonify({"error": "Vehicle not found"}), 404
        if (veh.get('status') or '').strip().lower() in ('maintenance', 'repair', 'service', 'sold', 'unavailable', 'inactive', 'disabled'):
            return jsonify({"error": f"Vehicle is currently in {veh['status']} status and cannot be booked"}), 400

        # Overlap guard: Prevent conflicting bookings on this physical unit with minute-level precision
        cur.execute("""
            SELECT id, start_date, end_date, start_time, end_time, status, customer_name
            FROM bookings
            WHERE vehicle_id = %s
              AND status IN ('Confirmed', 'Approved', 'Picked Up', 'Ongoing')
              AND start_date <= %s
              AND end_date >= %s
            ORDER BY start_date ASC
        """, (vehicle_id, end_date, start_date))
        candidates = cur.fetchall()
        for cand in candidates:
            if check_booking_collision(
                cand['start_date'], cand.get('start_time'), cand['end_date'], cand.get('end_time'),
                start_date, start_time, end_date, end_time
            ):
                conf_cname = cand.get('customer_name') or 'another customer'
                st_info = f" ({cand['start_time']})" if cand.get('start_time') else ""
                et_info = f" ({cand['end_time']})" if cand.get('end_time') else ""
                return jsonify({
                    "error": f"Vehicle {veh['brand']} {veh['model']} ({veh['plate_number']}) is already booked from {cand['start_date']}{st_info} to {cand['end_date']}{et_info} (by {conf_cname}, status: {cand['status']})."
                }), 409

        # Pricing calculations
        try:
            from datetime import datetime as _dt
            s_d = _dt.strptime(str(start_date)[:10], '%Y-%m-%d').date()
            e_d = _dt.strptime(str(end_date)[:10], '%Y-%m-%d').date()
            days = max(1, (e_d - s_d).days)
        except Exception:
            days = 1

        try:
            daily_rate = min(1000000.0, max(0.0, float(veh['daily_rate'] or 0.0)))
            base_price = min(10000000.0, max(0.0, float(data.get('base_price') or (daily_rate * days))))
            addon_price = min(10000000.0, max(0.0, float(data.get('addon_price') or 0.0)))
            driver_fee = min(10000000.0, max(0.0, float(data.get('driver_fee') or 0.0)))
            delivery_fee = min(10000000.0, max(0.0, float(data.get('delivery_fee') or 0.0)))
            discount_amount = min(10000000.0, max(0.0, float(data.get('discount_amount') or 0.0)))

            default_total = max(0.0, (base_price + addon_price + driver_fee + delivery_fee) - discount_amount)
            total_price = min(10000000.0, max(0.0, float(data.get('total_price') if data.get('total_price') is not None else default_total)))

            amount_paid = min(10000000.0, max(0.0, float(data.get('amount_paid') or 0.0)))
            balance_amount = min(10000000.0, max(0.0, float(data.get('balance_amount') if data.get('balance_amount') is not None else max(0.0, total_price - amount_paid))))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid numerical values in pricing or payment amounts"}), 400

        payment_method = str(data.get('payment_method') or 'Cash').strip()[:50]
        payment_status = str(data.get('payment_status') or ('Paid' if (amount_paid >= total_price and total_price > 0) else ('Partial' if amount_paid > 0 else 'Unpaid'))).strip()
        allowed_pay_statuses = ['Paid', 'Partial', 'Partially Paid', 'Unpaid', 'Refunded', 'Cancelled']
        if payment_status not in allowed_pay_statuses:
            payment_status = 'Unpaid'
        payment_type = str(data.get('payment_type') or ('Full' if amount_paid >= total_price else 'Downpayment')).strip()[:30]

        # Status: Walk-in can be directly Confirmed or Picked Up
        status = str(data.get('status') or 'Confirmed').strip()
        allowed_walkin_statuses = ['Pending', 'Confirmed', 'Approved', 'Picked Up', 'Completed', 'Cancelled']
        if status not in allowed_walkin_statuses:
            status = 'Confirmed'
        rental_type = str(data.get('rental_type') or 'Self Drive').strip()[:30]
        pickup_location = str(data.get('pickup_location') or 'Main Office / Garage').strip()[:150]
        dispatch_location = str(data.get('dispatch_location') or data.get('dispatch_branch') or '').strip()[:150]
        if not dispatch_location:
            dispatch_location = str(veh.get('location') or pickup_location).strip()[:150]

        _ensure_location_exists(cur, dispatch_location)
        _ensure_location_exists(cur, pickup_location)

        destination = str(data.get('destination') or '').strip()[:100]
        rental_purpose = str(data.get('rental_purpose') or 'Walk-in Counter Rental').strip()[:100]
        dispatch_note = str(data.get('dispatch_note') or '').strip()[:300] or 'N/A'
        raw_addons = data.get('addons', '')
        addons = ",".join(raw_addons) if isinstance(raw_addons, list) else str(raw_addons)

        cur.execute("""
            INSERT INTO bookings (
                user_id, vehicle_id, start_date, end_date, start_time, end_time,
                pickup_location, dispatch_location, rental_type, service_type,
                customer_name, customer_phone, customer_address,
                emergency_name, emergency_phone, emergency_rel,
                base_price, addon_price, driver_fee, delivery_fee, discount_amount,
                total_price, amount_paid, balance_amount,
                status, payment_status, payment_type, payment_method,
                destination, rental_purpose, dispatch_note, addons, created_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, 'pickup',
                %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, NOW()
            ) RETURNING id, booking_id
        """, (
            user_id, vehicle_id, start_date, end_date, start_time, end_time,
            pickup_location, dispatch_location, rental_type,
            customer_name, customer_phone, customer_address,
            emergency_name, emergency_phone, emergency_rel,
            base_price, addon_price, driver_fee, delivery_fee, discount_amount,
            total_price, amount_paid, balance_amount,
            status, payment_status, payment_type, payment_method,
            destination, rental_purpose, dispatch_note, addons
        ))
        created_row = cur.fetchone()
        new_booking_id = (created_row.get('booking_id') or created_row.get('id')) if created_row else None
        if new_booking_id:
            try:
                cur.execute("UPDATE bookings SET id = %s WHERE booking_id = %s AND id IS NULL", (new_booking_id, new_booking_id))
            except Exception as _sync_err:
                print(f"WARN sync id with booking_id: {_sync_err}")

        # Record counter payment if money was collected
        if new_booking_id and amount_paid > 0:
            try:
                cur.execute("""
                    INSERT INTO payments (
                        booking_id, amount, method, status, reference_number
                    ) VALUES (
                        %s, %s, %s, 'Completed', %s
                    )
                """, (new_booking_id, amount_paid, payment_method, f"COUNTER-{new_booking_id}"))
            except Exception as pe:
                print(f"WARN walk-in payment insert: {pe}")

        # If booking is immediately Picked Up / Ongoing, update vehicle status to Rented
        if status.lower() in ('picked up', 'ongoing'):
            cur.execute("UPDATE vehicles SET status = 'Rented' WHERE id = %s", (vehicle_id,))
        elif status.lower() in ('confirmed', 'approved'):
            cur.execute("UPDATE vehicles SET status = 'Booked' WHERE id = %s", (vehicle_id,))

        commit_db()

        return jsonify({
            "success": True,
            "message": "Walk-in booking created successfully!",
            "booking_id": new_booking_id,
            "customer_name": customer_name,
            "user_id": user_id,
            "is_admin_registered": True,
            "status": status
        }), 201

    except Exception as e:
        import traceback as _tb
        print(f"ERROR create_walkin_booking: {_tb.format_exc()}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/bookings/<int:booking_id>', methods=['GET'])
@app.route('/api/bookings/<int:booking_id>', methods=['GET'])
@app.route('/admin/bookings/<int:booking_id>', methods=['GET'])
@app.route('/api/admin/bookings/<int:booking_id>', methods=['GET'])
def get_single_booking(booking_id):
    """Get single booking details."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT b.*, COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                   v.brand, v.model, v.plate_number, v.vehicle_image,
                   d.full_name AS driver_name, d.contact_info AS driver_phone
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.user_id
            LEFT JOIN vehicles v ON b.vehicle_id = v.vehicle_id
            LEFT JOIN drivers d ON b.driver_id = d.driver_id
            WHERE b.booking_id = %s

        """, (booking_id,))
        bk = cur.fetchone()
        if not bk:
            return jsonify({"error": "Booking not found."}), 404
        return jsonify(dict(bk)), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/bookings/cancelled', methods=['GET'])
@app.route('/api/bookings/cancelled', methods=['GET'])
def get_cancelled_bookings():
    """Get all cancelled bookings with pagination and sorting for admin panel."""
    try:
        # Get pagination parameters
        try:
            page = max(1, int(request.args.get('page', 1) or 1))
        except (ValueError, TypeError):
            page = 1
        try:
            page_size = int(request.args.get('page_size', 25) or 25)
        except (ValueError, TypeError):
            page_size = 25
        if page_size not in [10, 25, 50, 100]:
            page_size = 25
        sort_by = request.args.get('sort_by', 'cancellation_date_desc')
        
        # Calculate offset
        offset = (page - 1) * page_size
        
        # Determine sort order
        sort_clause = "b.created_at DESC"  # Default: cancellation date descending
        if sort_by == 'cancellation_date_asc':
            sort_clause = "b.created_at ASC"
        elif sort_by == 'customer_name':
            sort_clause = "u.full_name ASC"
        elif sort_by == 'original_booking_date':
            sort_clause = "b.created_at DESC"
        
        cur = get_cursor()
        
        # Get total count of cancelled bookings
        cur.execute("""
            SELECT COUNT(*) as total
            FROM bookings b
            WHERE b.status = 'Cancelled' OR b.status = 'Rejected'
        """)
        total_count = cur.fetchone()['total']
        
        # Get cancelled bookings with pagination
        query = f"""
            SELECT b.id, COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name, b.user_id,
                   CONCAT(v.brand, ' ', v.model, ' (', v.plate_number, ')') AS car,
                   b.start_date, b.end_date, b.total_price, b.status,
                   b.created_at AS booking_date,
                   b.created_at AS cancellation_date,
                   b.cancellation_reason,
                   b.cancelled_by,
                   b.payment_status
            FROM bookings b
            JOIN users u ON b.user_id = u.id
            JOIN vehicles v ON b.vehicle_id = v.id
            WHERE b.status = 'Cancelled' OR b.status = 'Rejected'
            ORDER BY {sort_clause}
            LIMIT %s OFFSET %s
        """
        
        cur.execute(query, (page_size, offset))
        data = cur.fetchall()
        bookings = [dict(row) for row in data]
        
        # Calculate total pages
        total_pages = (total_count + page_size - 1) // page_size
        
        return jsonify({
            'bookings': bookings,
            'pagination': {
                'page': page,
                'page_size': page_size,
                'total': total_count,
                'total_pages': total_pages
            }
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/bookings/<int:booking_id>/assign_driver', methods=['PUT'])
@app.route('/api/admin/bookings/<int:booking_id>/assign_driver', methods=['PUT'])
def assign_booking_driver(booking_id):

    """Assign an approved driver to a confirmed/pending booking."""

    data = request.json

    driver_id = data.get('driver_id')

    if not driver_id:

        return jsonify({"error": "driver_id is required"}), 400



    try:

        cur = get_cursor()

        

        # Verify driver is approved

        cur.execute("SELECT status FROM drivers WHERE id=%s", (driver_id,))

        drv = cur.fetchone()

        if not drv or drv['status'] != 'Approved':

            return jsonify({"error": "Selected driver is invalid or not approved."}), 400



        # Update booking

        cur.execute("UPDATE bookings SET driver_id=%s WHERE id=%s", (driver_id, booking_id))

        commit_db()

        return jsonify({"message": "Driver successfully assigned.", "booking_id": booking_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/bookings/<int:booking_id>/approve', methods=['PUT'])
@app.route('/api/bookings/<int:booking_id>/approve', methods=['PUT'])
def approve_booking(booking_id):
    """Approve a pending booking."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    try:

        cur = get_cursor()

        cur.execute("SELECT status FROM bookings WHERE id=%s", (booking_id,))

        row = cur.fetchone()

        if not row:

            return jsonify({"error": "Booking not found"}), 404

        if row['status'] != 'Pending':

            return jsonify({"error": f"Cannot approve a booking with status '{row['status']}'"}), 400

        cur.execute("UPDATE bookings SET status='Approved' WHERE id=%s", (booking_id,))

        # If booking was pending payment (cash), mark it as Paid and create payment record
        cur.execute("SELECT payment_status, total_price FROM bookings WHERE id=%s", (booking_id,))
        pay_row = cur.fetchone()
        if pay_row and pay_row['payment_status'] in ('Pending Payment', 'Unpaid'):
            total = float(pay_row.get('total_price') or 0)
            cur.execute("""
                UPDATE bookings
                SET payment_status = 'Paid', amount_paid = %s, balance_amount = 0
                WHERE id = %s
            """, (total, booking_id))
            # Insert a payment record
            try:
                cur.execute("""
                    INSERT INTO payments (booking_id, amount, method, reference_number, status)
                    VALUES (%s, %s, 'Cash (Over the counter)', 'CASH-CONFIRMED', 'Completed')
                """, (booking_id, total))
            except Exception:
                pass  # Don't block approval if payment insert fails


        

        # Ensure vehicle status is 'Booked'

        cur.execute("UPDATE vehicles SET status='Booked' WHERE id=(SELECT vehicle_id FROM bookings WHERE id=%s)", (booking_id,))

        

        commit_db()

        

        # Send SMS notification
        cur.execute(
            """SELECT b.user_id, v.brand, v.model, b.start_date
               FROM bookings b
               JOIN vehicles v ON b.vehicle_id = v.id
               WHERE b.id = %s""",
            (booking_id,)
        )
        b_data = cur.fetchone()
        if b_data:
            notification_service.notify_user(
                b_data['user_id'],
                "Booking Approved",
                f"Good news! Booking #{booking_id} for {b_data['brand']} {b_data['model']} starting {b_data['start_date']} has been approved.",
                'booking_approved'
            )

            

        # Log activity

        log_activity(

            admin_id=request.args.get('admin_id', 0),

            admin_name="Administrator",

            action='APPROVE_BOOKING',

            target_type='BOOKING',

            target_id=str(booking_id),

            details=f"Approved booking #{booking_id}"

        )



        return jsonify({"message": "Booking approved", "booking_id": booking_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()


@app.route('/bookings/<int:booking_id>/mark-paid', methods=['POST'])
@app.route('/admin/bookings/<int:booking_id>/mark-paid', methods=['POST'])
@app.route('/api/bookings/<int:booking_id>/mark-paid', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/mark-paid', methods=['POST'])
def mark_booking_paid(booking_id):
    """Mark a booking as Fully Paid with support for payment method surcharge (e.g. Card Terminal 3.5%)."""
    data = request.get_json(silent=True) or {}
    payment_method = (data.get('payment_method') or 'Cash (Over the counter)').strip()[:50]
    try:
        payment_fee = max(0.0, float(data.get('payment_fee', 0.0) or 0.0))
        payment_fee_percent = max(0.0, float(data.get('payment_fee_percent', 0.0) or 0.0))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid payment fee format"}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT total_price, amount_paid, balance_amount, status, payment_status FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": "Booking not found"}), 404

        current_total = float(b['total_price'] or 0)
        current_paid = float(b['amount_paid'] or 0)
        balance = max(0.0, current_total - current_paid)

        new_total = current_total + payment_fee
        new_paid = current_paid + balance + payment_fee

        cur.execute("""
            UPDATE bookings
            SET payment_status = 'Paid',
                payment_method = %s,
                payment_fee = %s,
                payment_fee_percent = %s,
                total_price = %s,
                amount_paid = %s,
                balance_amount = 0.00
            WHERE id = %s
        """, (payment_method, payment_fee, payment_fee_percent, new_total, new_paid, booking_id))

        # Insert a payment record for the collected balance
        try:
            cur.execute("""
                INSERT INTO payments (booking_id, amount, method, reference_number, status)
                VALUES (%s, %s, %s, %s, 'Completed')
            """, (booking_id, balance + payment_fee, payment_method, f"PAID-{booking_id}"))
        except Exception:
            pass

        commit_db()
        return jsonify({
            "message": "Booking marked as Fully Paid.",
            "booking_id": booking_id,
            "total_price": new_total,
            "amount_paid": new_paid,
            "payment_fee": payment_fee,
            "payment_method": payment_method
        }), 200
    except Exception as e:
        if 'cur' in locals():
            try: get_db().rollback()
            except Exception: pass
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()





@app.route('/admin/bookings/<int:booking_id>/related-bookings', methods=['GET'])

@app.route('/api/admin/bookings/<int:booking_id>/related-bookings', methods=['GET'])

@app.route('/admin/bookings/related-bookings', methods=['GET'])
@app.route('/api/admin/bookings/related-bookings', methods=['GET'])

def get_related_customer_bookings(booking_id=None):

    """

    Returns other bookings for the same customer (by user_id or customer_name/phone).

    Used to prompt Super Admin whether to sync Name/Phone to all bookings.

    """

    is_authorized, err_resp = verify_admin_access(super_admin_only=False)

    if not is_authorized:

        return err_resp



    b_id = booking_id or request.args.get('booking_id')

    if not b_id:

        return jsonify({"error": "Booking ID is required"}), 400



    try:

        cur = get_cursor()

        cur.execute("SELECT id, user_id, customer_name, customer_phone FROM bookings WHERE id = %s", (b_id,))

        bk = cur.fetchone()

        if not bk:

            return jsonify({"error": "Booking not found"}), 404



        orig_uid = bk.get('user_id')

        orig_cname = (bk.get('customer_name') or '').strip()

        orig_cphone = (bk.get('customer_phone') or '').strip()



        rows = []

        if orig_uid:

            cur.execute("""

                SELECT b.id, b.start_date, b.end_date, b.status, v.brand, v.model, v.plate_number

                FROM bookings b

                LEFT JOIN vehicles v ON b.vehicle_id = v.id

                WHERE b.user_id = %s AND b.id != %s

                ORDER BY b.id DESC

            """, (orig_uid, b_id))

            rows = cur.fetchall() or []

        elif orig_cname:

            if orig_cphone:

                cur.execute("""

                    SELECT b.id, b.start_date, b.end_date, b.status, v.brand, v.model, v.plate_number

                    FROM bookings b

                    LEFT JOIN vehicles v ON b.vehicle_id = v.id

                    WHERE b.id != %s AND (

                        LOWER(TRIM(b.customer_name)) = LOWER(TRIM(%s))

                        OR (b.customer_phone IS NOT NULL AND b.customer_phone != '' AND b.customer_phone = %s)

                    )

                    ORDER BY b.id DESC

                """, (b_id, orig_cname, orig_cphone))

            else:

                cur.execute("""

                    SELECT b.id, b.start_date, b.end_date, b.status, v.brand, v.model, v.plate_number

                    FROM bookings b

                    LEFT JOIN vehicles v ON b.vehicle_id = v.id

                    WHERE b.id != %s AND LOWER(TRIM(b.customer_name)) = LOWER(TRIM(%s))

                    ORDER BY b.id DESC

                """, (b_id, orig_cname))

            rows = cur.fetchall() or []



        results = []

        for r in rows:

            car_label = f"{r.get('brand') or ''} {r.get('model') or ''}".strip()

            if r.get('plate_number'):

                car_label += f" ({r['plate_number']})"

            results.append({

                "id": r['id'],

                "car": car_label or 'Vehicle N/A',

                "start_date": str(r.get('start_date') or ''),

                "end_date": str(r.get('end_date') or ''),

                "status": r.get('status') or 'Unknown'

            })



        return jsonify({

            "count": len(results),

            "customer_name": bk.get('customer_name') or '',

            "bookings": results

        })

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()





@app.route('/admin/bookings/<int:booking_id>/edit-details', methods=['POST', 'PUT'])
@app.route('/api/admin/bookings/<int:booking_id>/edit-details', methods=['POST', 'PUT'])
@app.route('/admin/bookings/edit-details', methods=['POST', 'PUT'])
@app.route('/api/admin/bookings/edit-details', methods=['POST', 'PUT'])
def edit_booking_details_super_admin(booking_id=None):
    """
    Super Admin exclusive endpoint to modify customer information and booking details.
    Allows updating:
    - customer_name
    - customer_phone
    - destination
    - rental_purpose
    - reason (for audit log)
    Also synchronizes with users table if booking is linked to a customer user account.
    """
    is_authorized, err_resp = verify_admin_access(super_admin_only=False)
    if not is_authorized:
        return err_resp

    data = request.get_json(silent=True) or {}
    b_id = booking_id or data.get('booking_id')
    if not b_id:
        return jsonify({"error": "Booking ID is required"}), 400

    admin_id = (
        data.get('admin_id') or data.get('requester_id') or
        request.args.get('admin_id') or request.headers.get('X-Admin-Id')
    )
    customer_name = str(data.get('customer_name') or '').strip()
    customer_phone = str(data.get('customer_phone') or '').strip()
    destination = str(data.get('destination') or '').strip()
    rental_purpose = str(data.get('rental_purpose') or '').strip()
    reason = str(data.get('reason') or '').strip()

    if not customer_name or len(customer_name) < 2:
        return jsonify({"error": "Customer name must be at least 2 characters long."}), 400
    if len(customer_name) > 120:
        return jsonify({"error": "Customer name cannot exceed 120 characters."}), 400

    # Sanitize and validate Philippine mobile or telephone number if provided (optional)
    if customer_phone:
        ok_ph, err_ph, clean_phone = _validate_phone_ph_py(customer_phone, "Customer phone")
        if not ok_ph:
            return jsonify({"error": err_ph}), 400
        customer_phone = clean_phone
    else:
        customer_phone = None

    if len(destination) > 150:
        return jsonify({"error": "Destination cannot exceed 150 characters."}), 400
    if len(rental_purpose) > 150:
        return jsonify({"error": "Rental purpose cannot exceed 150 characters."}), 400
    if len(reason) > 200:
        return jsonify({"error": "Update reason cannot exceed 200 characters."}), 400

    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, user_id, customer_name, customer_phone, destination, rental_purpose, status
            FROM bookings
            WHERE id = %s
        """, (b_id,))
        bk = cur.fetchone()
        if not bk:
            return jsonify({"error": "Booking not found"}), 404

        # Track changes for audit log
        changes = []
        if bk['customer_name'] != customer_name:
            changes.append(f"Customer Name: '{bk['customer_name']}' -> '{customer_name}'")
        if (bk['customer_phone'] or '') != customer_phone:
            changes.append(f"Phone: '{bk['customer_phone'] or 'N/A'}' -> '{customer_phone}'")
        if (bk.get('destination') or '') != destination:
            changes.append(f"Destination: '{bk.get('destination') or 'None'}' -> '{destination}'")
        if (bk.get('rental_purpose') or '') != rental_purpose:
            changes.append(f"Purpose: '{bk.get('rental_purpose') or 'None'}' -> '{rental_purpose}'")

        # Update bookings record
        cur.execute("""
            UPDATE bookings
            SET customer_name = %s,
                customer_phone = %s,
                destination = %s,
                rental_purpose = %s
            WHERE id = %s
        """, (customer_name, customer_phone, destination or None, rental_purpose or None, b_id))

        dispatch_location = str(data.get('dispatch_location') or data.get('dispatch_branch') or '').strip()
        pickup_location = str(data.get('pickup_location') or '').strip()
        if dispatch_location:
            if (bk.get('dispatch_location') or '') != dispatch_location:
                changes.append(f"Dispatch Branch: '{bk.get('dispatch_location') or 'None'}' -> '{dispatch_location}'")
            cur.execute("UPDATE bookings SET dispatch_location = %s WHERE id = %s", (dispatch_location, b_id))
            _ensure_location_exists(cur, dispatch_location)
        if pickup_location:
            if (bk.get('pickup_location') or '') != pickup_location:
                changes.append(f"Pickup Location: '{bk.get('pickup_location') or 'None'}' -> '{pickup_location}'")
            cur.execute("UPDATE bookings SET pickup_location = %s WHERE id = %s", (pickup_location, b_id))
            _ensure_location_exists(cur, pickup_location)

        # Check if user requested to apply Name and Phone to other bookings of the same customer
        apply_to_all = bool(data.get('apply_to_all'))
        synced_other_ids = []
        if apply_to_all and (bk['customer_name'] != customer_name or (bk.get('customer_phone') or '') != customer_phone):
            orig_uid = bk.get('user_id')
            orig_cname = (bk.get('customer_name') or '').strip()
            orig_cphone = (bk.get('customer_phone') or '').strip()

            other_rows = []
            if orig_uid:
                cur.execute("SELECT id FROM bookings WHERE user_id = %s AND id != %s", (orig_uid, b_id))
                other_rows = cur.fetchall() or []
            elif orig_cname:
                if orig_cphone:
                    cur.execute("""
                        SELECT id FROM bookings
                        WHERE id != %s AND (
                            LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
                            OR (customer_phone IS NOT NULL AND customer_phone != '' AND customer_phone = %s)
                        )
                    """, (b_id, orig_cname, orig_cphone))
                else:
                    cur.execute("""
                        SELECT id FROM bookings
                        WHERE id != %s AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
                    """, (b_id, orig_cname))
                other_rows = cur.fetchall() or []

            other_ids = [r['id'] for r in other_rows]
            if other_ids:
                cur.execute("""
                    UPDATE bookings
                    SET customer_name = %s,
                        customer_phone = %s
                    WHERE id = ANY(%s)
                """, (customer_name, customer_phone, other_ids))
                synced_other_ids = other_ids
                changes.append(f"Synced Name and Phone to {len(other_ids)} other booking(s): #{', #'.join(map(str, other_ids))}")

        # Sync linked user account if present
        if bk.get('user_id'):
            try:
                cur.execute("""
                    UPDATE users
                    SET full_name = COALESCE(NULLIF(%s, ''), full_name),
                        phone_number = COALESCE(NULLIF(%s, ''), phone_number)
                    WHERE id = %s AND role IN ('customer', 'renter')
                """, (customer_name, customer_phone, bk['user_id']))
            except Exception as ue:
                print(f"Warning: Failed to sync linked user profile #{bk['user_id']}: {ue}")

        commit_db()

        # Audit log entry
        admin_name = "Super Admin"
        if admin_id:
            try:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (admin_id,))
                a_row = cur.fetchone()
                if a_row and a_row.get('full_name'):
                    admin_name = a_row['full_name']
            except Exception:
                pass

        change_summary = "; ".join(changes) if changes else "No field changes detected"
        if reason:
            change_summary += f" | Note: {reason}"

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action=f"Edited Booking Details #{b_id}",
            target_type="booking",
            target_id=b_id,
            details=change_summary
        )

        return jsonify({
            "success": True,
            "message": f"Booking details successfully updated by Super Admin.{f' Synced Name and Phone to {len(synced_other_ids)} other booking(s).' if synced_other_ids else ''}",
            "booking_id": b_id,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "destination": destination,
            "rental_purpose": rental_purpose,
            "synced_booking_ids": synced_other_ids,
            "changes": changes
        }), 200
    except Exception as e:
        if 'cur' in locals():
            try: get_db().rollback()
            except Exception: pass
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/bookings/<int:booking_id>/mark-no-show', methods=['POST'])
@app.route('/admin/bookings/<int:booking_id>/mark-no-show', methods=['POST'])
@app.route('/api/bookings/<int:booking_id>/mark-no-show', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/mark-no-show', methods=['POST'])
def mark_no_show(booking_id):

    """Mark a booking as No Show. Full forfeit if Paid; cancel if Unpaid."""
    try:
        from datetime import datetime, timezone, timedelta
        PH = timezone(timedelta(hours=8))
        now_ph = datetime.now(tz=PH)

        cur = get_cursor()
        cur.execute("""
            SELECT b.id, b.status, b.payment_status, b.vehicle_id, b.user_id,
                   b.start_date, b.start_time, COALESCE(u.full_name, 'Unknown') as customer_name
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.id
            WHERE b.id = %s
        """, (booking_id,))
        bk = cur.fetchone()
        if not bk:
            return jsonify({"error": "Booking not found."}), 404

        st = (bk['status'] or '').lower()
        if st not in ('confirmed', 'approved'):
            return jsonify({"error": f"Cannot mark as No Show — booking status is '{bk['status']}'."}), 409

        # Verify pickup time has already passed
        pickup_date = bk['start_date']
        if hasattr(pickup_date, 'date'):
            pickup_date = pickup_date.date()
        pickup_time_raw = bk.get('start_time') or '06:00'
        if hasattr(pickup_time_raw, 'strftime'):
            pickup_time_str = pickup_time_raw.strftime('%H:%M')
        else:
            pickup_time_str = str(pickup_time_raw)[:5]
        try:
            ph_hour, ph_min = map(int, pickup_time_str.split(':'))
        except Exception:
            ph_hour, ph_min = 6, 0
        pickup_dt = datetime(pickup_date.year, pickup_date.month, pickup_date.day, ph_hour, ph_min, tzinfo=PH)
        if now_ph < pickup_dt:
            fmt = pickup_dt.strftime('%B %d, %Y at %I:%M %p')
            return jsonify({"error": f"Cannot mark as No Show before the scheduled pickup time ({fmt})."}), 409

        # Mark booking as No Show
        cur.execute("UPDATE bookings SET status = 'No Show' WHERE id = %s", (booking_id,))

        # Release vehicle
        if bk['vehicle_id']:
            cur.execute("UPDATE vehicles SET status = 'Available' WHERE id = %s", (bk['vehicle_id'],))

        # Refund policy: Paid → full forfeit (keep Paid), Unpaid → set to Cancelled
        if (bk['payment_status'] or '').lower() not in ('paid',):
            cur.execute("UPDATE bookings SET payment_status = 'Cancelled' WHERE id = %s", (booking_id,))

        commit_db()

        # Notify customer in-app
        if bk['user_id']:
            try:
                notification_service.notify_user(
                    bk['user_id'],
                    "Booking Marked as No Show",
                    f"Your booking #{booking_id} has been marked as No Show because you did not arrive at the scheduled pickup time. "
                    + ("Your payment has been forfeited per our no-show policy." if (bk['payment_status'] or '').lower() == 'paid' else "No charge was applied."),
                    'no_show'
                )
            except Exception as n_err:
                print(f"[mark_no_show] customer notify error: {n_err}")

        # Notify all admins in-app
        try:
            notification_service.notify_admins_inapp(
                f"🚫 No Show: Booking #{booking_id}",
                f"Booking #{booking_id} for '{bk['customer_name']}' has been marked as No Show by admin.",
                'no_show_alert',
                type='no_show_alert',
                booking_id=booking_id
            )
        except Exception as n_err:
            print(f"[mark_no_show] admin notify error: {n_err}")

        return jsonify({"message": "Booking marked as No Show.", "booking_id": booking_id}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/inspections/submit', methods=['POST'])
@app.route('/api/inspections/submit', methods=['POST'])
def submit_inspection():
    """Submit a vehicle inspection (pickup or return)."""
    try:
        booking_id = request.form.get('booking_id')
        inspection_type = request.form.get('inspection_type') # 'pickup' or 'return'
        mileage = request.form.get('mileage')
        fuel_level = request.form.get('fuel_level')
        notes = request.form.get('notes')
        inspector_id = request.form.get('inspector_id')
        fuel_charge = request.form.get('fuel_charge')
        fuel_charge_notes = request.form.get('fuel_charge_notes')
        
        # Policy: Pickup defaults to Full Tank if unspecified
        if inspection_type == 'pickup' and (not fuel_level or not str(fuel_level).strip()):
            fuel_level = 'Full'
        
        if not booking_id or not inspection_type:
            return jsonify({"error": "Missing required fields"}), 400

        cur = get_cursor()

        # Fetch booking details first to validate status & dates
        cur.execute("SELECT start_date, start_time, end_date, end_time, service_type, vehicle_id, status FROM bookings WHERE id = %s", (booking_id,))
        bk = cur.fetchone()
        if not bk:
            return jsonify({"error": "Booking not found."}), 404

        b_status = (bk.get('status') or '').strip().lower()

        # Guard: Cannot inspect cancelled or no-show bookings
        if b_status in ('cancelled', 'no show', 'noshow', 'rejected'):
            return jsonify({"error": f"Cannot submit inspection for a booking marked as '{bk.get('status')}'. Please update booking status first."}), 400

        # ── Guard: Mileage reading validation (cannot decrease) ──
        if mileage is None or not str(mileage).strip():
            return jsonify({"error": "Mileage reading is required."}), 400

        try:
            new_mileage = float(str(mileage).strip())
            if new_mileage < 0 or new_mileage > 9999999999:
                return jsonify({"error": "Mileage must be between 0 and 9,999,999,999 km."}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid mileage number format."}), 400

        if notes and len(str(notes)) > 300:
            return jsonify({"error": "Inspection notes cannot exceed 300 characters."}), 400
        if fuel_charge_notes and len(str(fuel_charge_notes)) > 150:
            return jsonify({"error": "Fuel charge notes cannot exceed 150 characters."}), 400

        vehicle_id = bk.get('vehicle_id')
        current_odometer = 0.0
        if vehicle_id:
            cur.execute("SELECT odometer FROM vehicles WHERE id = %s", (vehicle_id,))
            v_row = cur.fetchone()
            if v_row and v_row.get('odometer') is not None:
                try:
                    current_odometer = float(v_row['odometer'])
                except (ValueError, TypeError):
                    current_odometer = 0.0

        if inspection_type == 'pickup':
            if new_mileage < current_odometer:
                return jsonify({
                    "error": f"Pickup mileage ({new_mileage:,.0f} km) cannot be lower than the vehicle's current odometer ({current_odometer:,.0f} km)."
                }), 400
        elif inspection_type == 'return':
            cur.execute("""
                SELECT mileage FROM vehicle_inspections 
                WHERE booking_id = %s AND inspection_type = 'pickup' 
                ORDER BY id DESC LIMIT 1
            """, (booking_id,))
            p_insp = cur.fetchone()
            pickup_mileage = None
            if p_insp and p_insp.get('mileage') is not None and str(p_insp['mileage']).strip() != '':
                try:
                    pickup_mileage = float(p_insp['mileage'])
                except (ValueError, TypeError):
                    pickup_mileage = None

            min_required = pickup_mileage if pickup_mileage is not None else current_odometer
            min_label = "pickup inspection mileage" if pickup_mileage is not None else "vehicle current odometer"

            if new_mileage < min_required:
                return jsonify({
                    "error": f"Return mileage ({new_mileage:,.0f} km) cannot be lower than the {min_label} ({min_required:,.0f} km). Mileage reading cannot decrease."
                }), 400

        from datetime import datetime, timezone, timedelta, date
        PH = timezone(timedelta(hours=8))
        now_ph = datetime.now(tz=PH)

        if inspection_type == 'pickup':
            # ── Guard 1: pickup datetime not yet reached (allow 1 hour before) ──
            pickup_date = bk['start_date']
            if isinstance(pickup_date, str):
                try:
                    pickup_date = datetime.strptime(pickup_date[:10], '%Y-%m-%d').date()
                except Exception:
                    pickup_date = None
            elif hasattr(pickup_date, 'date'):
                pickup_date = pickup_date.date()

            if pickup_date:
                pickup_time_str = bk.get('start_time') or '06:00'
                if hasattr(pickup_time_str, 'strftime'):
                    pickup_time_str = pickup_time_str.strftime('%H:%M')
                try:
                    ph_hour, ph_min = map(int, str(pickup_time_str)[:5].split(':'))
                except Exception:
                    ph_hour, ph_min = 6, 0

                pickup_dt = datetime(pickup_date.year, pickup_date.month, pickup_date.day, ph_hour, ph_min, tzinfo=PH)
                allow_from = pickup_dt - timedelta(hours=1)

                if now_ph < allow_from:
                    fmt_time = pickup_dt.strftime('%I:%M %p')
                    fmt_allow = allow_from.strftime('%I:%M %p')
                    return jsonify({
                        "error": f"Pickup inspection can be done starting at {fmt_allow} (1 hour before scheduled pickup on {pickup_dt.strftime('%B %d, %Y')} at {fmt_time})."
                    }), 409

            # ── Guard 2: same vehicle already picked up by another booking ─
            vehicle_id = bk['vehicle_id']
            if vehicle_id:
                cur.execute("""
                    SELECT id FROM bookings
                    WHERE vehicle_id = %s
                      AND id != %s
                      AND LOWER(status) IN ('picked up', 'ongoing')
                """, (vehicle_id, booking_id))
                conflict = cur.fetchone()
                if conflict:
                    return jsonify({
                        "error": f"This vehicle is currently in use by Booking #{conflict['id']}. It must be returned first before it can be picked up for another booking."
                    }), 409

        # Handle photos upload
        photo_urls = []
        if 'photos' in request.files:
            files = request.files.getlist('photos')[:10]  # Max 10 photos per inspection
            for file in files:
                if file and file.filename:
                    if not is_allowed_image(file):
                        continue
                    try:
                        file.seek(0, 2)
                        f_sz = file.tell()
                        file.seek(0)
                        if f_sz > 15 * 1024 * 1024:  # 15MB limit
                            continue
                    except Exception:
                        pass
                    filename = f"inspect_{booking_id}_{inspection_type}_{int(datetime.now().timestamp())}_{secure_filename(file.filename)}"
                    file_data = file.read()
                    supabase.storage.from_('uploads').upload(
                        path=filename,
                        file=file_data,
                        file_options={"content-type": file.content_type}
                    )
                    url = supabase.storage.from_('uploads').get_public_url(filename)
                    photo_urls.append(url)

        # Save to database only after all guards pass
        import json
        cur.execute("""
            INSERT INTO vehicle_inspections (booking_id, inspection_type, photos, mileage, fuel_level, notes, inspector_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (booking_id, inspection_type, json.dumps(photo_urls), mileage, fuel_level, notes, inspector_id))
        
        inspection_id = cur.fetchone()['id']

        # Auto-update booking and vehicle status based on inspection type
        vehicle_id = bk['vehicle_id']
        if inspection_type == 'pickup':
            cur.execute("SELECT payment_status, balance_amount, total_price, amount_paid FROM bookings WHERE id = %s", (booking_id,))
            bp = cur.fetchone()
            if bp:
                b_bal = float(bp.get('balance_amount') if bp.get('balance_amount') is not None else max(0.0, float(bp.get('total_price') or 0) - float(bp.get('amount_paid') or 0)))
                if bp.get('payment_status') != 'Paid' and b_bal > 0:
                    allow_override = (request.is_json and request.json.get('override_unpaid', False)) or (request.form.get('override_unpaid') in ('true', '1'))
                    collect_cash = (request.is_json and request.json.get('collect_balance_cash', False)) or (request.form.get('collect_balance_cash') in ('true', '1'))
                    if collect_cash:
                        cur.execute("""
                            INSERT INTO payments (booking_id, amount, method, reference_number, status)
                            VALUES (%s, %s, 'Cash (Over the counter)', %s, 'Completed')
                        """, (booking_id, b_bal, f"CASH-INSPECT-{booking_id}"))
                        new_amt = float(bp.get('amount_paid') or 0) + b_bal
                        cur.execute("""
                            UPDATE bookings SET payment_status = 'Paid', amount_paid = %s, balance_amount = 0 WHERE id = %s
                        """, (new_amt, booking_id))
                    elif not allow_override:
                        return jsonify({
                            'error': f"Cannot complete pickup inspection. Booking #{booking_id} has an unsettled balance of PHP {b_bal:,.2f}. Full payment must be collected before vehicle handover.",
                            'requires_payment': True,
                            'balance_amount': b_bal
                        }), 400
            cur.execute("UPDATE bookings SET status = 'Picked Up' WHERE id = %s", (booking_id,))
            if vehicle_id:
                cur.execute("UPDATE vehicles SET status = 'Rented' WHERE id = %s", (vehicle_id,))
            
            # Late Pickup Time Deduction Logic
            s_type = (bk.get('service_type') or 'pickup').strip().lower()
            if s_type == 'pickup':
                pickup_date = bk['start_date']
                if isinstance(pickup_date, str):
                    try:
                        pickup_date = datetime.strptime(pickup_date[:10], '%Y-%m-%d').date()
                    except Exception:
                        pickup_date = None
                elif hasattr(pickup_date, 'date'):
                    pickup_date = pickup_date.date()

                if pickup_date:
                    pickup_time_str = bk.get('start_time') or '06:00'
                    if hasattr(pickup_time_str, 'strftime'):
                        pickup_time_str = pickup_time_str.strftime('%H:%M')
                    try:
                        ph_hour, ph_min = map(int, str(pickup_time_str)[:5].split(':'))
                    except Exception:
                        ph_hour, ph_min = 6, 0

                    scheduled_pickup_dt = datetime(pickup_date.year, pickup_date.month, pickup_date.day, ph_hour, ph_min, tzinfo=PH)
                    
                    if now_ph > scheduled_pickup_dt:
                        late_duration = now_ph - scheduled_pickup_dt
                        
                        # Fetch original end datetime
                        end_date = bk['end_date']
                        if isinstance(end_date, str):
                            try:
                                end_date = datetime.strptime(end_date[:10], '%Y-%m-%d').date()
                            except Exception:
                                end_date = None
                        elif hasattr(end_date, 'date'):
                            end_date = end_date.date()

                        if end_date:
                            end_time_str = bk.get('end_time') or '06:00'
                            if hasattr(end_time_str, 'strftime'):
                                end_time_str = end_time_str.strftime('%H:%M')
                            try:
                                end_hour, end_min = map(int, str(end_time_str)[:5].split(':'))
                            except Exception:
                                end_hour, end_min = 6, 0

                            scheduled_end_dt = datetime(end_date.year, end_date.month, end_date.day, end_hour, end_min, tzinfo=PH)
                            new_end_dt = scheduled_end_dt - late_duration
                            
                            # Limit new end datetime to be at least now_ph
                            if new_end_dt < now_ph:
                                new_end_dt = now_ph

                            new_end_date_str = new_end_dt.strftime('%Y-%m-%d')
                            new_end_time_str = new_end_dt.strftime('%H:%M')

                            cur.execute("""
                                UPDATE bookings 
                                SET end_date = %s, end_time = %s 
                                WHERE id = %s
                            """, (new_end_date_str, new_end_time_str, booking_id))
                            print(f"[submit_inspection] Late pickup detected. Deducted {late_duration.total_seconds() / 3600:.2f} hours. New end datetime: {new_end_date_str} {new_end_time_str}")
        elif inspection_type == 'return':
            cur.execute("UPDATE bookings SET status = 'Completed', completed_at = NOW() WHERE id = %s", (booking_id,))
            if vehicle_id:
                cur.execute("UPDATE vehicles SET status = 'Available' WHERE id = %s", (vehicle_id,))

        # ── Refueling Penalty: If returned without Full Tank and fuel_charge is applied ──
        applied_fuel_charge = 0.0
        if inspection_type == 'return' and fuel_charge:
            try:
                fc_amount = float(fuel_charge)
                if fc_amount > 0:
                    applied_fuel_charge = fc_amount
                    cur.execute("CREATE TABLE IF NOT EXISTS booking_penalties (id SERIAL PRIMARY KEY, booking_id INT, charge_type VARCHAR(50), penalty_type VARCHAR(50), amount DECIMAL(10,2) DEFAULT 0, notes TEXT, description TEXT, created_by INT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
                    cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS penalty_amount DECIMAL(10,2) DEFAULT 0")
                    fc_note = (fuel_charge_notes or '').strip() or f"Refueling Fee: Vehicle returned with {fuel_level} fuel (100% Full Tank required)."
                    cur.execute("""
                        INSERT INTO booking_penalties (booking_id, charge_type, penalty_type, amount, notes, description, created_by)
                        VALUES (%s, 'fuel', 'fuel', %s, %s, %s, %s)
                    """, (booking_id, applied_fuel_charge, fc_note, fc_note, inspector_id))

                    # Recalculate total penalties and balance
                    cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (booking_id,))
                    total_penalty = cur.fetchone()['total']

                    cur.execute("SELECT total_price, amount_paid, user_id FROM bookings WHERE id = %s", (booking_id,))
                    b_row = cur.fetchone()
                    if b_row:
                        new_balance = float(b_row['total_price'] or 0) + float(total_penalty) - float(b_row['amount_paid'] or 0)
                        p_status = 'Unpaid'
                        if new_balance <= 0:
                            p_status = 'Paid'
                            new_balance = 0.0
                        elif float(b_row['amount_paid'] or 0) > 0:
                            p_status = 'Partially Paid'

                        cur.execute("""
                            UPDATE bookings
                            SET penalty_amount = %s, balance_amount = %s, payment_status = %s
                            WHERE id = %s
                        """, (float(total_penalty), new_balance, p_status, booking_id))

                        c_uid = b_row.get('user_id')
                        if c_uid:
                            try:
                                from notifications import Notification_Service
                                Notification_Service().notify_user(
                                    c_uid,
                                    "⛽ Refueling Charge Applied",
                                    f"Vehicle returned with {fuel_level} fuel. A refueling fee of ₱{applied_fuel_charge:,.2f} was added to Booking #{booking_id} (Full Tank return required).",
                                    "fuel_charge"
                                )
                                Notification_Service().notify_admins_inapp(
                                    "⛽ Refuel Fee Added",
                                    f"Booking #{booking_id}: ₱{applied_fuel_charge:,.2f} refuel charge applied for returning at {fuel_level} fuel.",
                                    "admin_refuel_alert"
                                )
                            except Exception as _ne:
                                print(f"[submit_inspection] Refuel notification error: {_ne}")
            except Exception as _fe:
                print(f"[submit_inspection] Refuel fee error: {_fe}")

        # ── Driver Overtime Policy Processing (Return Inspection) ──
        applied_driver_ot = 0.0
        driver_ot_collection = 'direct_cash'
        if inspection_type == 'return':
            try:
                raw_ot_hours = request.form.get('driver_ot_hours')
                driver_ot_collection = request.form.get('driver_ot_collection_method') or 'direct_cash'
                driver_ot_notes = (request.form.get('driver_ot_notes') or '').strip()

                if raw_ot_hours is not None and str(raw_ot_hours).strip() != '':
                    ot_hrs = float(str(raw_ot_hours).strip())
                    if ot_hrs > 0:
                        ot_rate = 95.0
                        try:
                            cur.execute("SELECT value FROM settings WHERE key = 'driver_overtime_rate' LIMIT 1")
                            _ot_row = cur.fetchone()
                            if _ot_row and _ot_row.get('value'):
                                ot_rate = float(_ot_row['value'])
                        except Exception:
                            ot_rate = 95.0
                        ot_amount = ot_hrs * ot_rate
                        applied_driver_ot = ot_amount

                        cur.execute("""
                            UPDATE bookings
                            SET driver_ot_hours = %s,
                                driver_ot_rate = %s,
                                driver_ot_amount = %s,
                                driver_ot_collection_method = %s,
                                driver_ot_notes = %s
                            WHERE id = %s
                        """, (ot_hrs, ot_rate, ot_amount, driver_ot_collection, driver_ot_notes, booking_id))

                        if driver_ot_collection == 'company_charge':
                            cur.execute("CREATE TABLE IF NOT EXISTS booking_penalties (id SERIAL PRIMARY KEY, booking_id INT, charge_type VARCHAR(50), penalty_type VARCHAR(50), amount DECIMAL(10,2) DEFAULT 0, notes TEXT, description TEXT, created_by INT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
                            cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS penalty_amount DECIMAL(10,2) DEFAULT 0")
                            ot_desc = f"Driver Overtime: {ot_hrs:g} hrs @ ₱{ot_rate:,.2f}/hr"
                            if driver_ot_notes:
                                ot_desc += f" - {driver_ot_notes}"
                            cur.execute("""
                                INSERT INTO booking_penalties (booking_id, charge_type, penalty_type, amount, notes, description, created_by)
                                VALUES (%s, 'driver_ot', 'driver_ot', %s, %s, %s, %s)
                            """, (booking_id, ot_amount, ot_desc, ot_desc, inspector_id))

                            # Recalculate total penalties and balance
                            cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (booking_id,))
                            total_penalty = cur.fetchone()['total']

                            cur.execute("SELECT total_price, amount_paid, user_id FROM bookings WHERE id = %s", (booking_id,))
                            b_row = cur.fetchone()
                            if b_row:
                                new_balance = float(b_row['total_price'] or 0) + float(total_penalty) - float(b_row['amount_paid'] or 0)
                                p_status = 'Unpaid'
                                if new_balance <= 0:
                                    p_status = 'Paid'
                                    new_balance = 0.0
                                elif float(b_row['amount_paid'] or 0) > 0:
                                    p_status = 'Partially Paid'

                                cur.execute("""
                                    UPDATE bookings
                                    SET penalty_amount = %s, balance_amount = %s, payment_status = %s
                                    WHERE id = %s
                                """, (float(total_penalty), new_balance, p_status, booking_id))
            except Exception as _ote:
                print(f"[submit_inspection] Driver OT fee error: {_ote}")

        # ── Auto-update Vehicle Master Odometer and Fuel Level ──
        distance_driven = None
        if vehicle_id:
            try:
                if mileage and str(mileage).strip().isdigit() and int(mileage) >= 0:
                    new_odom = int(mileage)
                    cur.execute("UPDATE vehicles SET odometer = %s WHERE id = %s", (new_odom, vehicle_id))
                if fuel_level and str(fuel_level).strip():
                    cur.execute("UPDATE vehicles SET fuel_level = %s WHERE id = %s", (str(fuel_level).strip(), vehicle_id))
            except Exception as _ve:
                print(f"[submit_inspection] Vehicle master update warning: {_ve}")

            if inspection_type == 'return':
                try:
                    cur.execute("SELECT mileage FROM vehicle_inspections WHERE booking_id = %s AND inspection_type = 'pickup' ORDER BY id DESC LIMIT 1", (booking_id,))
                    p_row = cur.fetchone()
                    if p_row and p_row['mileage'] and str(p_row['mileage']).strip().isdigit() and mileage and str(mileage).strip().isdigit():
                        p_mileage = int(p_row['mileage'])
                        r_mileage = int(mileage)
                        if r_mileage >= p_mileage:
                            distance_driven = r_mileage - p_mileage
                except Exception as _de:
                    print(f"[submit_inspection] Distance calc warning: {_de}")

                # Low Fuel / Maintenance Warnings push notifications to Admins
                try:
                    # Get fuel alert threshold from settings
                    cur.execute("SELECT value FROM settings WHERE key = 'low_fuel_alert_threshold'")
                    thresh_row = cur.fetchone()
                    threshold_str = thresh_row['value'] if thresh_row else '1/4'

                    def parse_fuel_to_val(fl):
                        if not fl:
                            return 99
                        fl_lower = str(fl).strip().lower()
                        if 'empty' in fl_lower:
                            return 0
                        if 'reserve' in fl_lower or 'low' in fl_lower:
                            return 1
                        if '1/4' in fl_lower or 'quarter' in fl_lower:
                            return 2
                        if '1/2' in fl_lower or 'half' in fl_lower:
                            return 3
                        if '3/4' in fl_lower:
                            return 4
                        if 'full' in fl_lower:
                            return 5
                        return 99

                    is_low_fuel = False
                    if fuel_level:
                        threshold_val = parse_fuel_to_val(threshold_str)
                        reported_val = parse_fuel_to_val(fuel_level)
                        if reported_val <= threshold_val:
                            is_low_fuel = True
                    
                    is_due_maintenance = False
                    cur.execute("SELECT name, next_service_schedule, odometer FROM vehicles WHERE id = %s", (vehicle_id,))
                    veh_info = cur.fetchone()
                    if veh_info:
                        svc_date = veh_info['next_service_schedule']
                        if svc_date:
                            from datetime import timedelta, date
                            if isinstance(svc_date, str):
                                try:
                                    svc_date = datetime.strptime(svc_date[:10], '%Y-%m-%d').date()
                                except Exception:
                                    svc_date = None
                            elif hasattr(svc_date, 'date'):
                                svc_date = svc_date.date()
                            
                            # Alert if next service is within 7 days or past
                            if svc_date and svc_date <= (datetime.now().date() + timedelta(days=7)):
                                is_due_maintenance = True

                        v_name = veh_info['name'] or f"Vehicle #{vehicle_id}"
                        from notifications import notification_service
                        if is_low_fuel:
                            notification_service.notify_admins_inapp(
                                "⛽ Low Fuel Alert",
                                f"Vehicle '{v_name}' (Odometer: {mileage} km) was returned with low fuel level: {fuel_level}.",
                                'admin_low_fuel_alert',
                                type='admin_low_fuel_alert',
                                booking_id=booking_id
                            )
                        if is_due_maintenance:
                            notification_service.notify_admins_inapp(
                                "🔧 Maintenance Schedule Alert",
                                f"Vehicle '{v_name}' is due for maintenance. Next service date: {veh_info['next_service_schedule']}.",
                                'admin_maintenance_alert',
                                type='admin_maintenance_alert',
                                booking_id=booking_id
                            )
                except Exception as warning_err:
                    print(f"[submit_inspection] Warnings check error: {warning_err}")

        commit_db()

        res_payload = {
            "message": "Inspection submitted successfully",
            "id": inspection_id,
            "updated_odometer": mileage,
            "updated_fuel_level": fuel_level
        }
        if distance_driven is not None:
            res_payload["distance_driven"] = distance_driven
        if applied_fuel_charge > 0:
            res_payload["fuel_charge"] = applied_fuel_charge
        if applied_driver_ot > 0:
            res_payload["driver_ot_amount"] = applied_driver_ot
            res_payload["driver_ot_collection_method"] = driver_ot_collection

        return jsonify(res_payload), 201

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()







@app.route('/inspections/<int:booking_id>', methods=['GET'])
@app.route('/api/inspections/<int:booking_id>', methods=['GET'])
@app.route('/admin/inspections/<int:booking_id>', methods=['GET'])
@app.route('/api/admin/inspections/<int:booking_id>', methods=['GET'])
def get_inspections(booking_id):


    """Get all inspections for a booking."""

    try:

        cur = get_cursor()

        cur.execute("SELECT * FROM vehicle_inspections WHERE booking_id = %s ORDER BY created_at ASC", (booking_id,))

        inspections = cur.fetchall()

        return jsonify([dict(i) for i in inspections]), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/cancel-booking', methods=['POST'])
@app.route('/api/cancel-booking', methods=['POST'])
def user_cancel_booking():

    """Allow a user to cancel their own booking. Applies 20% non-refundable fee if < 48h before pickup."""

    try:

        data = request.get_json(silent=True) or {}
        booking_id = data.get('booking_id')
        user_id    = data.get('user_id')
        reason     = str(data.get('reason', 'No reason provided') or 'No reason provided').strip()[:250]

        if not booking_id:
            return jsonify({"error": "booking_id is required"}), 400
        try:
            booking_id = int(booking_id)
            user_id = int(user_id) if user_id else None
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid booking_id or user_id format"}), 400

        cur = get_cursor()
        cur.execute("""
            SELECT user_id, status, vehicle_id, start_date,
                   amount_paid, total_price, payment_status, points_redeemed
            FROM bookings WHERE id = %s
        """, (booking_id,))
        booking = cur.fetchone()

        if not booking:
            return jsonify({"error": "Booking not found"}), 404

        if user_id and int(booking['user_id']) != int(user_id):
            return jsonify({"error": "Unauthorized. You can only cancel your own bookings."}), 403

        if booking['status'] not in ['Pending', 'Confirmed', 'Approved']:
            return jsonify({"error": f"Cannot cancel a booking that is '{booking['status']}'"}), 400

        # ?? 48-hour cancellation policy ??????????????????????????????????
        import datetime as _dtm
        amount_paid = float(booking.get('amount_paid') or booking.get('total_price') or 0)
        refund_amount = 0.0
        non_refundable_fee = 0.0
        new_payment_status = 'Cancelled'

        if booking['status'] == 'Confirmed' and amount_paid > 0:
            # Parse pickup date
            start_raw = booking['start_date']
            if isinstance(start_raw, (_dtm.date, _dtm.datetime)):
                pickup_dt = _dtm.datetime.combine(start_raw if isinstance(start_raw, _dtm.date) else start_raw.date(),
                                                   _dtm.time(6, 0))
            else:
                try:
                    pickup_dt = _dtm.datetime.strptime(str(start_raw)[:10], '%Y-%m-%d').replace(hour=6)
                except Exception:
                    pickup_dt = _dtm.datetime.now()

            hours_until_pickup = (pickup_dt - _dtm.datetime.now()).total_seconds() / 3600

            # Read configurable cancellation policy from DB settings
            try:
                _sc = get_cursor()
                _sc.execute("SELECT key, value FROM settings WHERE key IN ('cancellation_deadline_hours', 'cancellation_penalty_percent')")
                _sv = {r['key']: r['value'] for r in _sc.fetchall()}
                deadline_hours = float(_sv.get('cancellation_deadline_hours', 48))
                penalty_pct    = float(_sv.get('cancellation_penalty_percent', 20)) / 100.0
            except Exception:
                deadline_hours = 48.0
                penalty_pct    = 0.20

            penalty_pct_display = int(round(penalty_pct * 100))

            if hours_until_pickup >= deadline_hours:
                # Full refund
                refund_amount = amount_paid
                non_refundable_fee = 0.0
                new_payment_status = 'Refund Pending'
            else:
                # Non-refundable reservation fee per cancellation policy
                non_refundable_fee = round(amount_paid * penalty_pct, 2)
                refund_amount = round(amount_paid - non_refundable_fee, 2)
                new_payment_status = 'Refund Pending' if refund_amount > 0 else 'Cancelled'
        # ?????????????????????????????????????????????????????????????????

        # Ensure refund columns exist
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_amount NUMERIC(12,2)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_note TEXT")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ")
        commit_db()

        cur.execute("""
            UPDATE bookings
            SET status = 'Cancelled',
                balance_amount = 0.00,
                points_earned = 0,
                payment_status = %s,
                cancellation_reason = %s,
                cancelled_by = 'customer',
                cancelled_at = NOW(),
                refund_amount = %s,
                refund_note = %s
            WHERE id = %s
        """, (new_payment_status, reason,
              refund_amount if refund_amount > 0 else None,
              f"Non-refundable fee: PHP {non_refundable_fee:.2f} (cancelled < {int(deadline_hours)}h before pickup, {penalty_pct_display}% policy)" if non_refundable_fee > 0 else None,
              booking_id))

        if booking['vehicle_id']:
            cur.execute("UPDATE vehicles SET status = 'Available' WHERE id = %s", (booking['vehicle_id'],))

        # Refund redeemed loyalty points
        redeemed = int(booking.get('points_redeemed', 0) or 0)
        if redeemed > 0:
            cur.execute("UPDATE users SET loyalty_points = loyalty_points + %s WHERE id = %s", (redeemed, booking['user_id']))

        commit_db()

        # Notifications
        try:
            if refund_amount > 0:
                notif_msg = (f"Booking #{booking_id} cancelled. "
                             f"Refund of PHP {refund_amount:,.2f} will be processed."
                             + (f" Note: {penalty_pct_display}% reservation fee (PHP {non_refundable_fee:,.2f}) is non-refundable as cancelled < {int(deadline_hours)}h before pickup." if non_refundable_fee > 0 else ""))
            else:
                notif_msg = f"Booking #{booking_id} cancelled. No refund applicable."
            notification_service.notify_user(booking['user_id'], "Booking Cancelled", notif_msg, 'booking_cancelled')
        except Exception:
            pass

        # Notify admins about the cancellation
        try:
            _cur_cn = get_cursor()
            _cur_cn.execute("SELECT full_name FROM users WHERE id = %s", (booking['user_id'],))
            _urow = _cur_cn.fetchone()
            _uname = _urow['full_name'] if _urow else f'User #{booking["user_id"]}'
            _admin_msg = f"Booking #{booking_id} cancelled by customer {_uname}. Reason: {reason}."
            if refund_amount > 0:
                _admin_msg += f" Refund of PHP {refund_amount:,.2f} is pending."
            notification_service.notify_admins_inapp(
                "Booking Cancelled by Customer",
                _admin_msg,
                'admin_booking_cancelled',
                type='admin_booking_cancelled',
                booking_id=booking_id
            )
            
            # Also notify admins of the refund request if there's a refund pending
            if refund_amount > 0:
                notification_service.notify_admins_inapp(
                    "Refund Request",
                    f"Refund request of PHP {refund_amount:,.2f} for cancelled booking #{booking_id} by {_uname}.",
                    'admin_refund_request',
                    type='admin_refund_request',
                    booking_id=booking_id
                )
        except Exception as _admin_err:
            print(f"Admin cancel notification error: {_admin_err}")

        return jsonify({
            "message": "Booking cancelled successfully.",
            "refund_amount": refund_amount,
            "non_refundable_fee": non_refundable_fee,
            "refund_status": new_payment_status
        }), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/bookings/<int:booking_id>/reject', methods=['PUT'])
@app.route('/api/bookings/<int:booking_id>/reject', methods=['PUT'])
def reject_booking(booking_id):

    """Reject a pending booking."""

    try:

        cur = get_cursor()

        cur.execute("SELECT status, vehicle_id, user_id, points_redeemed FROM bookings WHERE id=%s", (booking_id,))
        row = cur.fetchone()
        
        if not row:
            return jsonify({"error": "Booking not found"}), 404
            
        if row['status'] != 'Pending':
            return jsonify({"error": f"Cannot reject a booking with status '{row['status']}'"}), 400

        cur.execute("UPDATE bookings SET status='Rejected' WHERE id=%s", (booking_id,))

        # Refund redeemed loyalty points
        redeemed = int(row.get('points_redeemed', 0) or 0)
        if redeemed > 0:
            cur.execute("UPDATE users SET loyalty_points = loyalty_points + %s WHERE id = %s", (redeemed, row['user_id']))

        commit_db()

        

        # Send in-app notification
        notification_service.notify_user(
            row['user_id'],
            "Booking Rejected",
            f"Booking #{booking_id} has been rejected. Please contact our support team for assistance.",
            'booking_rejected'
        )

            

        return jsonify({"message": "Booking rejected", "booking_id": booking_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/bookings/<int:booking_id>/trigger-refund', methods=['POST'])
@app.route('/api/bookings/<int:booking_id>/trigger-refund', methods=['POST'])
def trigger_refund(booking_id):
    """Admin triggers a refund for a cancelled booking that was paid.
    Uses cancelled_at (or updated_at fallback) vs start_date to apply the 48h policy accurately."""
    try:
        import datetime as _dtm
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ")
        commit_db()

        cur.execute("""
            SELECT status, payment_status, amount_paid, total_price,
                   start_date, cancelled_at, user_id
            FROM bookings WHERE id = %s
        """, (booking_id,))
        booking = cur.fetchone()

        if not booking:
            return jsonify({"error": "Booking not found"}), 404
        if booking['status'] != 'Cancelled':
            return jsonify({"error": "Booking is not cancelled"}), 400
        if booking['payment_status'] in ['Refund Pending', 'Refunded']:
            return jsonify({"error": f"Booking already has payment_status: {booking['payment_status']}"}), 400

        amount_paid = float(booking.get('amount_paid') or booking.get('total_price') or 0)
        if amount_paid <= 0:
            return jsonify({"error": "No payment to refund"}), 400

        # Use cancelled_at if available, otherwise use NOW() as best estimate
        cancel_time = booking['cancelled_at']
        if cancel_time is None:
            cancel_dt = _dtm.datetime.now()
        elif isinstance(cancel_time, _dtm.datetime):
            cancel_dt = cancel_time.replace(tzinfo=None)
        else:
            cancel_dt = _dtm.datetime.fromisoformat(str(cancel_time)[:19])

        # Determine pickup datetime from start_date
        start_raw = booking['start_date']
        if isinstance(start_raw, (_dtm.date, _dtm.datetime)):
            pickup_dt = _dtm.datetime.combine(
                start_raw if isinstance(start_raw, _dtm.date) else start_raw.date(),
                _dtm.time(6, 0)
            )
        else:
            try:
                pickup_dt = _dtm.datetime.strptime(str(start_raw)[:10], '%Y-%m-%d').replace(hour=6)
            except Exception:
                pickup_dt = cancel_dt

        hours_before = (pickup_dt - cancel_dt).total_seconds() / 3600

        # Read configurable cancellation policy from DB settings
        try:
            _sc2 = get_cursor()
            _sc2.execute("SELECT key, value FROM settings WHERE key IN ('cancellation_deadline_hours', 'cancellation_penalty_percent')")
            _sv2 = {r['key']: r['value'] for r in _sc2.fetchall()}
            deadline_hours = float(_sv2.get('cancellation_deadline_hours', 48))
            penalty_pct    = float(_sv2.get('cancellation_penalty_percent', 20)) / 100.0
        except Exception:
            deadline_hours = 48.0
            penalty_pct    = 0.20

        penalty_pct_display = int(round(penalty_pct * 100))

        if hours_before >= deadline_hours:
            refund_amount = round(amount_paid, 2)
            non_refundable_fee = 0.0
            refund_note = f"Full refund - cancelled {hours_before:.1f}h before pickup (>= {int(deadline_hours)}h)"
        else:
            non_refundable_fee = round(amount_paid * penalty_pct, 2)
            refund_amount = round(amount_paid - non_refundable_fee, 2)
            refund_note = (f"{penalty_pct_display}% non-refundable: PHP {non_refundable_fee:.2f} - "
                           f"cancelled {hours_before:.1f}h before pickup (< {int(deadline_hours)}h). "
                           f"Cancel: {cancel_dt.strftime('%Y-%m-%d %H:%M')} | "
                           f"Pickup: {pickup_dt.strftime('%Y-%m-%d %H:%M')}.")

        new_status = 'Refund Pending' if refund_amount > 0 else 'Cancelled'

        cur.execute("""
            UPDATE bookings SET payment_status = %s, refund_amount = %s, refund_note = %s
            WHERE id = %s
        """, (new_status, refund_amount, refund_note, booking_id))
        commit_db()

        try:
            notification_service.notify_user(
                booking['user_id'], "Refund Initiated",
                f"A refund of PHP {refund_amount:,.2f} has been initiated for Booking #{booking_id}. "
                "Please submit your refund account details.",
                'refund_initiated'
            )
        except Exception:
            pass

        return jsonify({
            "message": "Refund triggered successfully.",
            "refund_amount": refund_amount,
            "non_refundable_fee": non_refundable_fee,
            "refund_status": new_status,
            "hours_before_pickup": round(hours_before, 1),
            "cancellation_time": cancel_dt.strftime('%Y-%m-%d %H:%M'),
            "pickup_time": pickup_dt.strftime('%Y-%m-%d %H:%M')
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/bookings/<int:booking_id>/refund-details', methods=['POST'])
@app.route('/api/bookings/<int:booking_id>/refund-details', methods=['POST'])
def submit_refund_details(booking_id):
    """Customer submits their preferred refund channel and account details."""
    try:
        data = request.get_json(silent=True) or {}
        user_id = data.get('user_id')
        refund_channel = data.get('refund_channel', '').strip()
        refund_account_name = data.get('refund_account_name', '').strip()
        refund_account_number = data.get('refund_account_number', '').strip()
        refund_notes = data.get('refund_notes', '').strip()

        if not refund_channel or not refund_account_name or not refund_account_number:
            return jsonify({"error": "Refund channel, account name, and account number are required."}), 400
        if len(refund_account_name) > 50:
            return jsonify({"error": "Account name cannot exceed 50 characters."}), 400
        if len(refund_account_number) > 20:
            return jsonify({"error": "Account number cannot exceed 20 characters."}), 400
        if refund_notes and len(refund_notes) > 200:
            return jsonify({"error": "Notes cannot exceed 200 characters."}), 400

        cur = get_cursor()

        # Ensure columns exist
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_channel VARCHAR(50)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_account_name VARCHAR(200)")
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS refund_account_number VARCHAR(100)")
        commit_db()

        cur.execute("SELECT user_id, payment_status FROM bookings WHERE id = %s", (booking_id,))
        booking = cur.fetchone()
        if not booking:
            return jsonify({"error": "Booking not found"}), 404
        if user_id and int(booking['user_id']) != int(user_id):
            return jsonify({"error": "Unauthorized"}), 403
        if booking['payment_status'] != 'Refund Pending':
            return jsonify({"error": "This booking is not pending a refund."}), 400

        note_parts = [f"Channel: {refund_channel}", f"Name: {refund_account_name}", f"Account: {refund_account_number}"]
        if refund_notes:
            note_parts.append(f"Notes: {refund_notes}")
        refund_detail_note = " | ".join(note_parts)

        cur.execute("""
            UPDATE bookings
            SET refund_channel = %s,
                refund_account_name = %s,
                refund_account_number = %s,
                refund_note = COALESCE(refund_note || ' | ', '') || %s
            WHERE id = %s
        """, (refund_channel, refund_account_name, refund_account_number, refund_detail_note, booking_id))
        commit_db()

        # Notify admins that customer submitted refund details
        try:
            _cur_rd = get_cursor()
            _cur_rd.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
            _bk_rd = _cur_rd.fetchone()
            if _bk_rd:
                _uid_rd = _bk_rd['user_id']
                _cur_rd.execute("SELECT full_name FROM users WHERE id = %s", (_uid_rd,))
                _urow_rd = _cur_rd.fetchone()
                _uname_rd = _urow_rd['full_name'] if _urow_rd else f'User #{_uid_rd}'
                notification_service.notify_admins_inapp(
                    "Refund Details Submitted",
                    f"{_uname_rd} submitted refund details for Booking #{booking_id}. "
                    f"Channel: {refund_channel}, Account: {refund_account_name} ({refund_account_number}).",
                    'admin_refund_request',
                    type='admin_refund_request',
                    booking_id=booking_id
                )
        except Exception as _rd_err:
            print(f"Admin refund notification error: {_rd_err}")

        return jsonify({"message": "Refund details submitted successfully."}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/bookings/<int:booking_id>/cancel', methods=['PUT'])
@app.route('/api/bookings/<int:booking_id>/cancel', methods=['PUT'])
def admin_cancel_booking(booking_id):

    """Cancel an approved/confirmed booking and trigger refund if needed."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    try:

        cur = get_cursor()

        cur.execute("SELECT status, payment_status, vehicle_id, user_id, points_redeemed FROM bookings WHERE id=%s", (booking_id,))
        booking = cur.fetchone()

        if not booking:
            return jsonify({"error": "Booking not found"}), 404

        # Determine if refund is needed
        new_payment_status = booking['payment_status']
        if booking['status'] in ['Approved', 'Confirmed'] or booking['payment_status'] == 'Paid':
            new_payment_status = 'Refund Pending'
        else:
            new_payment_status = 'Cancelled'

        cur.execute("""
            UPDATE bookings 
            SET status='Cancelled', payment_status=%s,
                cancelled_at = NOW() 
            WHERE id=%s
        """, (new_payment_status, booking_id))

        # Reset vehicle status to 'Available'
        if booking['vehicle_id']:
            cur.execute("UPDATE vehicles SET status='Available' WHERE id=%s", (booking['vehicle_id'],))

        # Refund redeemed loyalty points
        redeemed = int(booking.get('points_redeemed', 0) or 0)
        if redeemed > 0:
            cur.execute("UPDATE users SET loyalty_points = loyalty_points + %s WHERE id = %s", (redeemed, booking['user_id']))

        commit_db()



        reason = str((request.json or {}).get('reason', 'No reason provided') or 'No reason provided').strip()[:250]

        # Insert notification using a fresh connection to avoid transaction conflicts
        notif_error = None
        try:
            import psycopg
            from config import SUPABASE_DB_URL
            from psycopg.rows import dict_row
            notif_conn = psycopg.connect(conninfo=SUPABASE_DB_URL)
            notif_cur = notif_conn.cursor(row_factory=dict_row)
            notif_cur.execute(
                "INSERT INTO notifications (user_id, admin_id, title, message, type) VALUES (%s, NULL, %s, %s, %s)",
                (
                    booking['user_id'],
                    "Booking Cancelled",
                    f"Your booking #{booking_id} has been cancelled by our team. Reason: {reason}. A refund will be initiated if applicable.",
                    'booking_cancelled_by_admin'
                )
            )
            notif_conn.commit()
            notif_cur.close()
            notif_conn.close()
        except Exception as notif_err:
            notif_error = str(notif_err)

        notification_service.notify_user(

            booking['user_id'],

            "Booking Cancelled",

            f"Your booking #{booking_id} has been cancelled by our team. Reason: {reason}. A refund will be initiated if applicable.",

            'booking_cancelled_by_admin'

        )



        return jsonify({"message": f"Booking #{booking_id} cancelled. Payment status: {new_payment_status}", "notif_debug": notif_error or "ok", "user_id_used": booking['user_id']}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/bookings/<int:booking_id>/pickup', methods=['PUT'])
@app.route('/api/bookings/<int:booking_id>/pickup', methods=['PUT'])
def pickup_booking(booking_id):
    """Mark a booking as Picked Up. Enforces full payment or cash settlement at handover."""
    try:
        data = request.get_json(silent=True) or {}
        admin_id = data.get('admin_id') or request.args.get('admin_id', 0)
        collect_cash = data.get('collect_balance_cash', False)
        override_unpaid = data.get('override_unpaid', False)

        cur = get_cursor()

        cur.execute("""
            SELECT id, user_id, vehicle_id, total_price, amount_paid, balance_amount,
                   payment_status, payment_type, status, start_date, end_date
            FROM bookings WHERE id = %s
        """, (booking_id,))
        b_data = cur.fetchone()
        if not b_data:
            return jsonify({"error": "Booking not found"}), 404

        tot = float(b_data.get('total_price') or 0)
        amt_paid = float(b_data.get('amount_paid') or 0)
        bal = float(b_data.get('balance_amount') if b_data.get('balance_amount') is not None else max(0.0, tot - amt_paid))
        pay_stat = b_data.get('payment_status') or 'Unpaid'

        # Payment validation: vehicle cannot be released without full payment or cash collection
        norm_pay_stat = str(pay_stat or '').strip().lower()
        is_fully_paid = norm_pay_stat in ('paid', 'fully paid') or bal <= 0.0
        if not is_fully_paid and bal > 0:
            if collect_cash:
                cur.execute("""
                    INSERT INTO payments (booking_id, amount, method, reference_number, status)
                    VALUES (%s, %s, 'Cash (Over the counter)', %s, 'Completed')
                """, (booking_id, bal, f"CASH-PICKUP-{booking_id}"))
                new_amt_paid = amt_paid + bal
                cur.execute("""
                    UPDATE bookings
                    SET payment_status = 'Paid',
                        amount_paid = %s,
                        balance_amount = 0,
                        status = 'Picked Up'
                    WHERE id = %s
                """, (new_amt_paid, booking_id))
            elif override_unpaid:
                cur.execute("UPDATE bookings SET status='Picked Up' WHERE id=%s", (booking_id,))
            else:
                return jsonify({
                    "error": f"Cannot release vehicle. Booking #{booking_id} has an unsettled balance of PHP {bal:,.2f}. Full payment must be collected before vehicle handover.",
                    "balance_amount": bal,
                    "payment_status": pay_stat,
                    "requires_payment": True
                }), 400
        else:
            cur.execute("UPDATE bookings SET status='Picked Up' WHERE id=%s", (booking_id,))

        # Update vehicle status to Rented
        if b_data.get('vehicle_id'):
            cur.execute("UPDATE vehicles SET status = 'Rented' WHERE id = %s", (b_data['vehicle_id'],))

        commit_db()

        cur.execute(
            """SELECT b.user_id, v.brand, v.model, b.end_date
               FROM bookings b
               JOIN vehicles v ON b.vehicle_id = v.id
               WHERE b.id = %s""",
            (booking_id,)
        )
        notif_row = cur.fetchone()
        if notif_row:
            try:
                notification_service.notify_user(
                    notif_row['user_id'],
                    "Vehicle Picked Up",
                    f"Drive safely! Booking #{booking_id} for {notif_row['brand']} {notif_row['model']} is now active. Return by {notif_row['end_date']}.",
                    'booking_picked_up'
                )
            except Exception:
                pass

        try:
            log_activity(
                admin_id=admin_id,
                admin_name="Administrator",
                action='PICKUP_VEHICLE',
                target_type='BOOKING',
                target_id=str(booking_id),
                details=f"Marked booking #{booking_id} as Picked Up" + (" (Collected remaining balance in Cash)" if collect_cash else "")
            )
        except Exception:
            pass

        return jsonify({
            "message": "Vehicle marked as Picked Up" + (" with cash payment collected." if collect_cash else "."),
            "booking_id": booking_id
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()



@app.route('/bookings/<int:booking_id>/complete', methods=['PUT'])
@app.route('/api/bookings/<int:booking_id>/complete', methods=['PUT'])
def complete_booking(booking_id):
    """Mark a booking as Completed/Returned."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    try:

        cur = get_cursor()

        cur.execute("SELECT user_id, points_earned, total_price, status FROM bookings WHERE id=%s", (booking_id,))
        b_info = cur.fetchone()
        
        if not b_info:
            return jsonify({"error": "Booking not found"}), 404
            
        # Only award points if it was not already Completed
        if b_info['status'] != 'Completed':
            cur.execute("UPDATE bookings SET status='Completed', completed_at=NOW() WHERE id=%s", (booking_id,))
            
            # Reset vehicle status to 'Available'
            cur.execute("UPDATE vehicles SET status='Available' WHERE id=(SELECT vehicle_id FROM bookings WHERE id=%s)", (booking_id,))
            
            # Award points
            earned = int(b_info.get('points_earned', 0) or 0)
            if earned <= 0 and b_info.get('total_price'):
                try:
                    earned = int(float(b_info['total_price']) / 100)
                    cur.execute("UPDATE bookings SET points_earned=%s WHERE id=%s", (earned, booking_id))
                except Exception:
                    earned = 0
            if earned > 0:
                cur.execute("UPDATE users SET loyalty_points = loyalty_points + %s WHERE id = %s", (earned, b_info['user_id']))
                
            commit_db()

        

        cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
        b_data = cur.fetchone()
        if b_data:
            notification_service.notify_user(
                b_data['user_id'],
                "Booking Completed",
                f"Thank you for choosing Autoride! Booking #{booking_id} is now completed. We hope to see you again.",
                'booking_completed'

            )

            

        # Log activity

        log_activity(

            admin_id=request.args.get('admin_id', 0),

            admin_name="Administrator",

            action='COMPLETE_RENTAL',

            target_type='BOOKING',

            target_id=str(booking_id),

            details=f"Marked booking #{booking_id} as Completed/Returned"

        )

            

        return jsonify({"message": "Vehicle marked as Returned", "booking_id": booking_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/settings/driver_wage', methods=['GET', 'POST', 'PUT'])
@app.route('/api/settings/driver_wage', methods=['GET', 'POST', 'PUT'])
def handle_driver_wage():


    try:

        cur = get_cursor()

        if request.method == 'GET':

            cur.execute("SELECT value FROM system_settings WHERE key='driver_wage'")

            row = cur.fetchone()

            wage = row['value'] if row else '500'

            return jsonify({'wage': wage}), 200

            

        elif request.method in ('PUT', 'POST'):

            data = request.json

            wage = str(data.get('wage', '500'))

            cur.execute("""

                INSERT INTO system_settings (key, value) VALUES ('driver_wage', %s)

                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value

            """, (wage,))

            commit_db()

            return jsonify({'message': 'Wage updated', 'wage': wage}), 200

            

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



# ==================== ADMIN DRIVER APPROVAL ====================



@app.route('/drivers', methods=['GET'])
@app.route('/api/drivers', methods=['GET'])
def get_all_drivers():

    """Get all driver applications for admin panel."""

    try:

        cur = get_cursor()

        cur.execute("""

            SELECT id, user_id, full_name, license_number, contact_info, status, rejection_reason, license_document

            FROM drivers

            ORDER BY id DESC

        """)

        data = cur.fetchall()

        drivers = [dict(row) for row in data]

        return jsonify(drivers), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/drivers/<int:driver_id>/approve', methods=['PUT', 'POST'])
@app.route('/api/drivers/<int:driver_id>/approve', methods=['PUT', 'POST'])
def approve_driver(driver_id):

    """Approve a pending driver application."""

    try:

        cur = get_cursor()

        cur.execute("SELECT status FROM drivers WHERE id=%s", (driver_id,))

        row = cur.fetchone()

        if not row:

            return jsonify({"error": "Driver not found"}), 404

        if row['status'] != 'Pending':

            return jsonify({"error": f"Cannot approve a driver with status '{row['status']}'"}), 400



        cur.execute("UPDATE drivers SET status='Approved' WHERE id=%s", (driver_id,))

        commit_db()

        

        # Send SMS notification

        cur.execute(

            """SELECT d.user_id, u.full_name

               FROM drivers d

               JOIN users u ON d.user_id = u.id

               WHERE d.id = %s""",

            (driver_id,)

        )

        d_data = cur.fetchone()

        if d_data:
            notification_service.notify_user(
                d_data['user_id'],
                "Driver Application Approved",
                f"Congratulations, {d_data['full_name']}! Your driver application has been approved. You can now start accepting bookings.",
                'driver_approved'

            )

            

        return jsonify({"message": "Driver approved", "driver_id": driver_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/drivers/<int:driver_id>/reject', methods=['PUT', 'POST'])
@app.route('/api/drivers/<int:driver_id>/reject', methods=['PUT', 'POST'])
def reject_driver(driver_id):

    """Reject a pending driver application."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}

    reason = str(data.get('reason', '') or '').strip()[:250]

    try:

        cur = get_cursor()

        cur.execute("SELECT status FROM drivers WHERE id=%s", (driver_id,))

        row = cur.fetchone()

        if not row:

            return jsonify({"error": "Driver not found"}), 404

        if row['status'] != 'Pending':

            return jsonify({"error": f"Cannot reject a driver with status '{row['status']}'"}), 400



        cur.execute("UPDATE drivers SET status='Rejected', rejection_reason=%s WHERE id=%s", (reason, driver_id))

        commit_db()

        

        # Send SMS notification

        cur.execute("SELECT user_id FROM drivers WHERE id = %s", (driver_id,))

        d_data = cur.fetchone()

        if d_data:
            notification_service.notify_user(
                d_data['user_id'],
                "Driver Application Rejected",
                f"Your driver application was not approved. Reason: {reason}. You may re-apply once the issues are resolved.",
                'driver_rejected'

            )

            

        return jsonify({"message": "Driver rejected", "driver_id": driver_id}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



# ==================== DRIVER PORTAL API ====================



@app.route('/driver/apply', methods=['POST'])
@app.route('/api/driver/apply', methods=['POST'])
def apply_driver():

    # Ensure license_document column exists (safe migration)

    try:

        cur = get_cursor()

        cur.execute("ALTER TABLE drivers ADD COLUMN IF NOT EXISTS license_document VARCHAR(255)")

        cur.execute("ALTER TABLE drivers ADD COLUMN IF NOT EXISTS user_id INT")

        commit_db()

        cur.close()

    except Exception:

        pass



    user_id = request.form.get('user_id')

    full_name = request.form.get('full_name')

    license_number = request.form.get('license_number')

    contact_info = request.form.get('contact_info')



    if not all([user_id, full_name, license_number, contact_info]):

        return jsonify({"error": "Missing application details"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    full_name = str(full_name).strip()[:50]
    license_number = str(license_number).strip()[:30]
    contact_info = str(contact_info).strip()[:30]

    if 'license_document' not in request.files or request.files['license_document'].filename == '':

        return jsonify({"error": "Driver's license document is required"}), 400

    lic_file = request.files['license_document']
    _img_err = reject_non_image(lic_file, "Driver's license document", allow_pdf=True)
    if _img_err:
        return _img_err

    try:

        cur = get_cursor()



        # Check if already applied

        cur.execute("SELECT id FROM drivers WHERE user_id=%s", (user_id,))

        if cur.fetchone():

            return jsonify({"error": "Application already submitted for this user."}), 400



        # Save license document

        file = request.files['license_document']

        ext = os.path.splitext(secure_filename(file.filename))[1]

        filename = secure_filename(f"license_doc_{user_id}{ext}")

        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

        file.save(filepath)



        cur.execute("""

            INSERT INTO drivers (user_id, full_name, license_number, contact_info, license_document, status)

            VALUES (%s, %s, %s, %s, %s, 'Pending')

        """, (user_id, full_name, license_number, contact_info, filename))

        commit_db()

        return jsonify({"message": "Application submitted"}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()





@app.route('/driver/status', methods=['GET'])
@app.route('/api/driver/status', methods=['GET'])
def driver_status():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("SELECT id, status, rejection_reason FROM drivers WHERE user_id=%s ORDER BY id DESC LIMIT 1", (user_id,))

        row = cur.fetchone()

        if not row:

            return jsonify({"status": "Not Applied"}), 200

        return jsonify(dict(row)), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/driver/bookings', methods=['GET'])
@app.route('/api/driver/bookings', methods=['GET'])
def get_driver_bookings():

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()

        # Ensure user is an approved driver

        cur.execute("SELECT id FROM drivers WHERE user_id=%s AND status='Approved'", (user_id,))

        driver = cur.fetchone()

        if not driver:

            return jsonify({"error": "Driver not found or not approved"}), 403

            

        driver_id = driver['id']

        

        cur.execute("""

            SELECT b.id, b.start_date, b.end_date, b.pickup_location, b.status,

                   u.full_name AS client_name, u.phone AS client_phone,

                   v.brand, v.model, v.plate_number

            FROM bookings b

            JOIN users u ON b.user_id = u.id

            JOIN vehicles v ON b.vehicle_id = v.id

            WHERE b.driver_id = %s

            ORDER BY b.start_date DESC

        """, (driver_id,))

        rows = cur.fetchall()

        return jsonify([dict(r) for r in rows]), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/driver/bookings/<int:booking_id>/status', methods=['PUT'])
@app.route('/api/driver/bookings/<int:booking_id>/status', methods=['PUT'])
def update_driver_booking_status(booking_id):

    data = request.json

    user_id = data.get('user_id')

    new_status = data.get('status')

    

    if not user_id or not new_status:

        return jsonify({"error": "user_id and status required"}), 400

    new_status = str(new_status).strip()
    allowed_driver_statuses = ['Arrived', 'En Route', 'Picked Up', 'Completed', 'Cancelled']
    if new_status not in allowed_driver_statuses:
        return jsonify({"error": f"Invalid driver booking status. Allowed: {', '.join(allowed_driver_statuses)}"}), 400

    try:

        cur = get_cursor()

        # Ensure user is an approved driver

        cur.execute("SELECT id FROM drivers WHERE user_id=%s AND status='Approved'", (user_id,))

        driver = cur.fetchone()

        if not driver:

            return jsonify({"error": "Driver not found or not approved"}), 403

            

        driver_id = driver['id']

        

        # Verify driver is assigned to this booking

        cur.execute("SELECT id FROM bookings WHERE id=%s AND driver_id=%s", (booking_id, driver_id))

        booking = cur.fetchone()

        if not booking:

            return jsonify({"error": "Booking not found or not assigned to this driver"}), 403

            

        cur.execute("UPDATE bookings SET status=%s WHERE id=%s", (new_status, booking_id))

        commit_db()

        return jsonify({"message": "Booking status updated"}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



# ==================== ADMIN REPORTS & ANALYTICS ====================





@app.route('/admin/download-report', methods=['POST'])
@app.route('/api/admin/download-report', methods=['POST'])
def download_report():
    try:
        content = request.form.get('content', '')
        filename = request.form.get('filename', 'report.csv')
        mimetype = request.form.get('mimetype', 'text/csv')
        
        response = make_response(content)
        response.headers['Content-Type'] = f"{mimetype}; charset=utf-8"
        if mimetype == 'text/csv':
            response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        else:
            response.headers['Content-Disposition'] = 'inline'
            
        return response
    except Exception as e:
        print(f"Error in download_report: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/admin/detailed-stats', methods=['GET'])
@app.route('/api/admin/detailed-stats', methods=['GET'])
def get_detailed_stats():
    """Aggregated stats for the executive dashboard charts."""
    admin_id = request.args.get('admin_id')
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None
    chart_type = str(request.args.get('type') or '').strip()[:50] or None
    date_from = str(request.args.get('date_from') or '').strip()[:10] or None
    date_to = str(request.args.get('date_to') or '').strip()[:10] or None
    status_filter = str(request.args.get('status') or '').strip()[:30] or None
    vehicle_type = str(request.args.get('vehicle_type') or '').strip()[:50] or None
    filter_period = str(request.args.get('filter') or '').strip()[:30] or None

    try:
        cur = get_cursor()
        
        # Determine location filter
        location_filter = None
        if admin_id:
            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (admin_id,))
            adm = cur.fetchone()
            if adm and adm['role'] == 'admin' and adm['assigned_location']:
                location_filter = adm['assigned_location']

        def apply_filters(query, params, prefix_b='b', prefix_v='v', skip_status=False):
            if location_filter:
                query += f" AND {prefix_v}.location = %s"
                params.append(location_filter)
            if date_from:
                query += f" AND {prefix_b}.start_date >= %s"
                params.append(date_from)
            if date_to:
                query += f" AND {prefix_b}.start_date <= %s"
                params.append(date_to)
            if not skip_status and status_filter and status_filter != 'all':
                query += f" AND {prefix_b}.status = %s"
                params.append(status_filter)
            if vehicle_type and vehicle_type != 'all':
                query += f" AND {prefix_v}.type = %s"
                params.append(vehicle_type)
            return query, params

        # 1. Revenue & Bookings
        rev_query = """
            SELECT 
                SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END) as total_revenue,
                COUNT(b.id) as total_bookings
            FROM bookings b 
            JOIN vehicles v ON b.vehicle_id = v.id 
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        rev_params = []
        rev_query, rev_params = apply_filters(rev_query, rev_params, 'b', 'v', skip_status=False)
        cur.execute(rev_query, tuple(rev_params))
        basic_stats = cur.fetchone()
        
        # 2. Revenue Trend (Daily vs Monthly Aggregation)
        is_year_view = (filter_period == 'year')
        if not is_year_view and date_from and date_to:
            try:
                d_from = datetime.datetime.strptime(date_from, '%Y-%m-%d').date()
                d_to = datetime.datetime.strptime(date_to, '%Y-%m-%d').date()
                if (d_to - d_from).days > 90:
                    is_year_view = True
            except Exception:
                pass

        date_format = 'YYYY-MM' if is_year_view else 'YYYY-MM-DD'

        trend_query = f"""
            SELECT 
                TO_CHAR(b.start_date, '{date_format}') as day,
                SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END) as amount,
                COUNT(b.id) as booking_count
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        trend_params = []
        if not date_from and not date_to:
            trend_query += " AND b.start_date >= CURRENT_DATE - INTERVAL '90 days'"
        trend_query, trend_params = apply_filters(trend_query, trend_params, 'b', 'v', skip_status=False)
        trend_query += " GROUP BY day ORDER BY day ASC"
        cur.execute(trend_query, tuple(trend_params))
        raw_trend = cur.fetchall()

        if is_year_view:
            target_year = date_from[:4] if date_from else str(datetime.now().year)
            month_names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
            trend_map = {r['day']: r for r in raw_trend}
            revenue_trend = []
            for idx, m_num in enumerate(['01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12']):
                m_key = f"{target_year}-{m_num}"
                if m_key in trend_map:
                    row = trend_map[m_key]
                    revenue_trend.append({
                        "day": m_key,
                        "label": month_names[idx],
                        "amount": float(row.get('amount') or 0),
                        "booking_count": int(row.get('booking_count') or 0)
                    })
                else:
                    revenue_trend.append({
                        "day": m_key,
                        "label": month_names[idx],
                        "amount": 0.0,
                        "booking_count": 0
                    })
        else:
            revenue_trend = [{"day": r.get('day'), "amount": float(r.get('amount') or 0), "booking_count": int(r.get('booking_count') or 0)} for r in raw_trend]
        
        # 3. Fleet Distribution
        # For fleet, we don't have bookings 'b', just 'v'
        fleet_query = "SELECT status, COUNT(*) as count FROM vehicles v WHERE 1=1"
        fleet_params = []
        if location_filter:
            fleet_query += " AND v.location = %s"
            fleet_params.append(location_filter)
        if vehicle_type and vehicle_type != 'all':
            fleet_query += " AND v.type = %s"
            fleet_params.append(vehicle_type)
        fleet_query += " GROUP BY status"
        cur.execute(fleet_query, tuple(fleet_params))
        fleet_dist = cur.fetchall()
        
        # 4. Top Performing Vehicles
        top_query = """
            SELECT v.brand, v.model, v.plate_number, COUNT(b.id) as booking_count, 
                   COALESCE(SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END), 0) as revenue
            FROM vehicles v
            JOIN bookings b ON v.id = b.vehicle_id
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        top_params = []
        top_query, top_params = apply_filters(top_query, top_params, 'b', 'v', skip_status=False)
        top_query += " GROUP BY v.id, v.brand, v.model, v.plate_number ORDER BY revenue DESC LIMIT 5"
        cur.execute(top_query, tuple(top_params))
        top_vehicles = [{"brand": r.get('brand'), "model": r.get('model'), "plate_number": r.get('plate_number'), "booking_count": int(r.get('booking_count') or 0), "revenue": float(r.get('revenue') or 0)} for r in cur.fetchall()]

        # 5. Expenses calculation
        exp_query = "SELECT COALESCE(SUM(e.amount), 0) as total_expenses FROM vehicle_expenses e JOIN vehicles v ON e.vehicle_id = v.id WHERE 1=1"
        exp_params = []
        if location_filter:
            exp_query += " AND v.location = %s"
            exp_params.append(location_filter)
        if date_from:
            exp_query += " AND e.expense_date >= %s"
            exp_params.append(date_from)
        if date_to:
            exp_query += " AND e.expense_date <= %s"
            exp_params.append(date_to)
        if vehicle_type and vehicle_type != 'all':
            exp_query += " AND v.type = %s"
            exp_params.append(vehicle_type)
        cur.execute(exp_query, tuple(exp_params))
        total_expenses = float(cur.fetchone()['total_expenses'] or 0)

        # 6. Total Refunds
        ref_query = "SELECT COALESCE(SUM(b.refund_amount), 0) as total_refunds FROM bookings b JOIN vehicles v ON b.vehicle_id = v.id WHERE b.payment_status = 'Refunded'"
        ref_params = []
        if location_filter:
            ref_query += " AND v.location = %s"
            ref_params.append(location_filter)
        if date_from:
            ref_query += " AND b.start_date >= %s"
            ref_params.append(date_from)
        if date_to:
            ref_query += " AND b.start_date <= %s"
            ref_params.append(date_to)
        cur.execute(ref_query, tuple(ref_params))
        total_refunds = float(cur.fetchone()['total_refunds'] or 0)

        total_revenue = float(basic_stats['total_revenue'] or 0)
        net_profit = total_revenue - total_expenses - total_refunds

        return jsonify({
            "totalRevenue": total_revenue,
            "totalBookings": basic_stats['total_bookings'] or 0,
            "revenueTrend": revenue_trend,
            "fleetDistribution": fleet_dist,
            "topVehicles": top_vehicles,
            "totalExpenses": total_expenses,
            "totalRefunds": total_refunds,
            "netProfit": net_profit
        })

    except Exception as e:
        print(f"Error in detailed stats: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/reports/export-excel', methods=['GET', 'POST'])
@app.route('/api/admin/reports/export-excel', methods=['GET', 'POST'])
def export_reports_excel():
    """Generates an executive Excel (.xlsx) report complete with native interactive charts."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    import openpyxl
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import io

    admin_id = request.args.get('admin_id')
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None
    date_from = str(request.args.get('date_from') or '').strip()[:10] or None
    date_to = str(request.args.get('date_to') or '').strip()[:10] or None
    filter_period = str(request.args.get('filter', 'year') or 'year').strip()[:20]
    status_filter = str(request.args.get('status') or '').strip()[:30] or None
    vehicle_type = str(request.args.get('vehicle_type') or '').strip()[:50] or None

    try:
        cur = get_cursor()

        location_filter = None
        if admin_id:
            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (admin_id,))
            adm = cur.fetchone()
            if adm and adm['role'] == 'admin' and adm['assigned_location']:
                location_filter = adm['assigned_location']

        def apply_filters(query, params, prefix_b='b', prefix_v='v', skip_status=False):
            if location_filter:
                query += f" AND {prefix_v}.location = %s"
                params.append(location_filter)
            if date_from:
                query += f" AND {prefix_b}.start_date >= %s"
                params.append(date_from)
            if date_to:
                query += f" AND {prefix_b}.start_date <= %s"
                params.append(date_to)
            if not skip_status and status_filter and status_filter != 'all':
                query += f" AND {prefix_b}.status = %s"
                params.append(status_filter)
            if vehicle_type and vehicle_type != 'all':
                query += f" AND {prefix_v}.type = %s"
                params.append(vehicle_type)
            return query, params

        # 1. Summary Stats
        rev_query = """
            SELECT 
                SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END) as total_revenue,
                COUNT(b.id) as total_bookings
            FROM bookings b 
            JOIN vehicles v ON b.vehicle_id = v.id 
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        rev_params = []
        rev_query, rev_params = apply_filters(rev_query, rev_params, 'b', 'v', skip_status=False)
        cur.execute(rev_query, tuple(rev_params))
        basic_stats = cur.fetchone()
        total_revenue = float(basic_stats['total_revenue'] or 0)
        total_bookings = int(basic_stats['total_bookings'] or 0)

        # Expenses
        exp_query = "SELECT COALESCE(SUM(e.amount), 0) as total_expenses FROM vehicle_expenses e JOIN vehicles v ON e.vehicle_id = v.id WHERE 1=1"
        exp_params = []
        if location_filter:
            exp_query += " AND v.location = %s"
            exp_params.append(location_filter)
        if date_from:
            exp_query += " AND e.expense_date >= %s"
            exp_params.append(date_from)
        if date_to:
            exp_query += " AND e.expense_date <= %s"
            exp_params.append(date_to)
        if vehicle_type and vehicle_type != 'all':
            exp_query += " AND v.type = %s"
            exp_params.append(vehicle_type)
        cur.execute(exp_query, tuple(exp_params))
        total_expenses = float(cur.fetchone()['total_expenses'] or 0)
        net_profit = total_revenue - total_expenses
        avg_rev = int(total_revenue / total_bookings) if total_bookings > 0 else 0

        # Active fleet count
        fleet_query = "SELECT COUNT(*) as count FROM vehicles v WHERE 1=1 AND v.status != 'Inactive'"
        fleet_params = []
        if location_filter:
            fleet_query += " AND v.location = %s"
            fleet_params.append(location_filter)
        if vehicle_type and vehicle_type != 'all':
            fleet_query += " AND v.type = %s"
            fleet_params.append(vehicle_type)
        cur.execute(fleet_query, tuple(fleet_params))
        active_fleet = int(cur.fetchone()['count'] or 0)

        # Refunds
        xref_query = "SELECT COALESCE(SUM(b.refund_amount), 0) as total_refunds FROM bookings b JOIN vehicles v ON b.vehicle_id = v.id WHERE b.payment_status = 'Refunded'"
        xref_params = []
        if location_filter:
            xref_query += " AND v.location = %s"
            xref_params.append(location_filter)
        if date_from:
            xref_query += " AND b.start_date >= %s"
            xref_params.append(date_from)
        if date_to:
            xref_query += " AND b.start_date <= %s"
            xref_params.append(date_to)
        cur.execute(xref_query, tuple(xref_params))
        total_refunds_excel = float(cur.fetchone()['total_refunds'] or 0)
        net_profit = total_revenue - total_expenses - total_refunds_excel  # deduct refunds

        # 2. Trend Data
        is_year_view = (filter_period == 'year')
        if not is_year_view and date_from and date_to:
            try:
                d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
                d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
                if (d_to - d_from).days > 90:
                    is_year_view = True
            except Exception:
                pass

        date_format = 'YYYY-MM' if is_year_view else 'YYYY-MM-DD'
        trend_query = f"""
            SELECT 
                TO_CHAR(b.start_date, '{date_format}') as day,
                SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END) as amount,
                COUNT(b.id) as booking_count
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        trend_params = []
        if not date_from and not date_to:
            trend_query += " AND b.start_date >= CURRENT_DATE - INTERVAL '90 days'"
        trend_query, trend_params = apply_filters(trend_query, trend_params, 'b', 'v', skip_status=False)
        trend_query += " GROUP BY day ORDER BY day ASC"
        cur.execute(trend_query, tuple(trend_params))
        raw_trend = cur.fetchall()

        if is_year_view:
            target_year = date_from[:4] if date_from else str(datetime.now().year)
            month_names = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
            trend_map = {r['day']: r for r in raw_trend}
            chart_trend = []
            for idx, m_num in enumerate(['01', '02', '03', '04', '05', '06', '07', '08', '09', '10', '11', '12']):
                m_key = f"{target_year}-{m_num}"
                if m_key in trend_map:
                    row = trend_map[m_key]
                    chart_trend.append((month_names[idx], int(row.get('booking_count') or 0), float(row.get('amount') or 0)))
                else:
                    chart_trend.append((month_names[idx], 0, 0.0))
        else:
            chart_trend = [(r.get('day'), int(r.get('booking_count') or 0), float(r.get('amount') or 0)) for r in raw_trend]

        # 3. Top Vehicles
        top_query = """
            SELECT v.brand, v.model, v.plate_number, COUNT(b.id) as booking_count, 
                   COALESCE(SUM(CASE WHEN b.status = 'Cancelled' THEN (COALESCE(b.amount_paid, 0) - COALESCE(b.refund_amount, 0)) ELSE b.total_price END), 0) as revenue
            FROM vehicles v
            JOIN bookings b ON v.id = b.vehicle_id
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        top_params = []
        top_query, top_params = apply_filters(top_query, top_params, 'b', 'v', skip_status=False)
        top_query += " GROUP BY v.id, v.brand, v.model, v.plate_number ORDER BY revenue DESC LIMIT 5"
        cur.execute(top_query, tuple(top_params))
        top_vehs = cur.fetchall()

        # 4. Bookings list
        bks_query = """
            SELECT b.id, b.customer_name, b.customer_phone, v.brand, v.model, v.plate_number, 
                   b.start_date, b.end_date, b.total_price, b.status, b.payment_status
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            WHERE (b.status != 'Cancelled' OR (b.status = 'Cancelled' AND COALESCE(b.amount_paid, 0) > COALESCE(b.refund_amount, 0)))
        """
        bks_params = []
        bks_query, bks_params = apply_filters(bks_query, bks_params, 'b', 'v', skip_status=False)
        bks_query += " ORDER BY b.start_date ASC, b.id ASC"
        cur.execute(bks_query, tuple(bks_params))
        bookings_list = cur.fetchall()

        # 5. Expenses list
        exp_list_query = """
            SELECT e.expense_date, v.brand, v.model, v.plate_number, e.expense_type, e.amount, e.description, u.full_name as recorder_name
            FROM vehicle_expenses e
            JOIN vehicles v ON e.vehicle_id = v.id
            LEFT JOIN users u ON e.recorded_by = u.id
            WHERE 1=1
        """
        exp_list_params = []
        if location_filter:
            exp_list_query += " AND v.location = %s"
            exp_list_params.append(location_filter)
        if date_from:
            exp_list_query += " AND e.expense_date >= %s"
            exp_list_params.append(date_from)
        if date_to:
            exp_list_query += " AND e.expense_date <= %s"
            exp_list_params.append(date_to)
        if vehicle_type and vehicle_type != 'all':
            exp_list_query += " AND v.type = %s"
            exp_list_params.append(vehicle_type)
        exp_list_query += " ORDER BY e.expense_date DESC"
        cur.execute(exp_list_query, tuple(exp_list_params))
        expenses_list = cur.fetchall()

        # Determine friendly report title and filename based on filter/dates
        d_from = None
        d_to = None
        try:
            if date_from:
                d_from = datetime.strptime(date_from, "%Y-%m-%d").date()
            if date_to:
                d_to = datetime.strptime(date_to, "%Y-%m-%d").date()
        except Exception:
            d_from, d_to = None, None

        if d_from and d_to:
            if d_from == d_to:
                report_title = f"AUTORIDE SYSTEM - DAILY REPORT ({d_from.strftime('%B %d, %Y').upper()})"
                report_filename = f"AutoRide_DAILY_Report_{d_from.strftime('%Y-%m-%d')}.xlsx"
            elif filter_period == 'month' or (d_from.year == d_to.year and d_from.month == d_to.month and d_from.day == 1 and d_to.day >= 28):
                m_name = d_from.strftime('%B')
                report_title = f"AUTORIDE SYSTEM - MONTHLY REPORT ({m_name.upper()} {d_from.year})"
                report_filename = f"AutoRide_MONTHLY_Report_{d_from.year}_{d_from.strftime('%m')}_{m_name}.xlsx"
            elif filter_period == 'year' or (d_from.year == d_to.year and d_from.month == 1 and d_from.day == 1 and d_to.month == 12 and d_to.day == 31):
                report_title = f"AUTORIDE SYSTEM - ANNUAL REPORT ({d_from.year})"
                report_filename = f"AutoRide_ANNUAL_Report_{d_from.year}.xlsx"
            else:
                report_title = f"AUTORIDE SYSTEM - CUSTOM PERIOD REPORT ({d_from.strftime('%b %d, %Y').upper()} TO {d_to.strftime('%b %d, %Y').upper()})"
                report_filename = f"AutoRide_CUSTOM_Report_{d_from.strftime('%Y-%m-%d')}_to_{d_to.strftime('%Y-%m-%d')}.xlsx"
        elif filter_period == 'year':
            yr = datetime.now().year
            report_title = f"AUTORIDE SYSTEM - ANNUAL REPORT ({yr})"
            report_filename = f"AutoRide_ANNUAL_Report_{yr}.xlsx"
        elif filter_period == 'month':
            now_dt = datetime.now()
            m_name = now_dt.strftime('%B')
            report_title = f"AUTORIDE SYSTEM - MONTHLY REPORT ({m_name.upper()} {now_dt.year})"
            report_filename = f"AutoRide_MONTHLY_Report_{now_dt.year}_{now_dt.strftime('%m')}_{m_name}.xlsx"
        elif filter_period == 'day':
            now_dt = datetime.now()
            report_title = f"AUTORIDE SYSTEM - DAILY REPORT ({now_dt.strftime('%B %d, %Y').upper()})"
            report_filename = f"AutoRide_DAILY_Report_{now_dt.strftime('%Y-%m-%d')}.xlsx"
        else:
            report_title = "AUTORIDE SYSTEM - ALL-TIME EXECUTIVE PERFORMANCE REPORT"
            report_filename = "AutoRide_ALL_TIME_Report.xlsx"

        # BUILD WORKBOOK
        wb = openpyxl.Workbook()

        # Sheet 1: Executive Dashboard
        ws_dash = wb.active
        ws_dash.title = "Executive Summary"
        ws_dash.views.sheetView[0].showGridLines = True

        # Header Title Banner
        ws_dash["A1"] = report_title
        ws_dash["A1"].font = Font(name="Calibri", size=15, bold=True, color="FFFFFF")
        ws_dash["A1"].fill = PatternFill(start_color="00B14F", end_color="00B14F", fill_type="solid")
        ws_dash["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws_dash.merge_cells("A1:N2")

        # Subtitle Banner
        date_subtitle = f"Period: {date_from or 'All Time'} to {date_to or 'Present'} | Generated: {datetime.now().strftime('%b %d, %Y %I:%M %p')}"
        ws_dash["A3"] = date_subtitle
        ws_dash["A3"].font = Font(name="Calibri", size=10, italic=True, color="64748B")
        ws_dash["A3"].alignment = Alignment(horizontal="center", vertical="center")
        ws_dash.merge_cells("A3:N3")

        # 5 Symmetrical Horizontal KPI Cards across Columns A to N (Rows 5-7)
        margin_pct = (net_profit / total_revenue * 100) if total_revenue > 0 else 0.0
        kpi_cards = [
            {
                "cols": (1, 3),  # A:C
                "title": "TOTAL REVENUE",
                "value": f"PHP {total_revenue:,.2f}",
                "sub": f"Avg: PHP {avg_rev:,.2f} / booking",
                "val_color": "00B14F"
            },
            {
                "cols": (4, 6),  # D:F
                "title": "TOTAL BOOKINGS",
                "value": f"{total_bookings:,}",
                "sub": f"Fleet: {active_fleet} active vehicles",
                "val_color": "1E293B"
            },
            {
                "cols": (7, 9),  # G:I
                "title": "TOTAL EXPENSES",
                "value": f"PHP {total_expenses:,.2f}",
                "sub": "Operations & Maintenance",
                "val_color": "DC2626"
            },
            {
                "cols": (10, 12),  # J:L
                "title": "TOTAL REFUNDS",
                "value": f"PHP {total_refunds_excel:,.2f}",
                "sub": "Processed Refunds",
                "val_color": "DC2626"
            },
            {
                "cols": (13, 14),  # M:N
                "title": "NET PROFIT",
                "value": f"PHP {net_profit:,.2f}",
                "sub": f"Operating Margin: {margin_pct:.1f}%",
                "val_color": "00B14F" if net_profit >= 0 else "DC2626"
            }
        ]

        thin_border = Border(left=Side(style='thin', color='CBD5E1'), right=Side(style='thin', color='CBD5E1'),
                             top=Side(style='thin', color='CBD5E1'), bottom=Side(style='thin', color='CBD5E1'))
        card_header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        card_body_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

        for card in kpi_cards:
            c_start, c_end = card["cols"]
            col_start_letter = get_column_letter(c_start)
            col_end_letter = get_column_letter(c_end)

            top_cell = ws_dash[f"{col_start_letter}5"]
            top_cell.value = card["title"]
            top_cell.font = Font(name="Calibri", size=9, bold=True, color="FFFFFF")
            top_cell.fill = card_header_fill
            top_cell.alignment = Alignment(horizontal="center", vertical="center")
            top_cell.border = thin_border
            ws_dash.merge_cells(f"{col_start_letter}5:{col_end_letter}5")

            val_cell = ws_dash[f"{col_start_letter}6"]
            val_cell.value = card["value"]
            val_cell.font = Font(name="Calibri", size=14, bold=True, color=card["val_color"])
            val_cell.fill = card_body_fill
            val_cell.alignment = Alignment(horizontal="center", vertical="center")
            val_cell.border = thin_border
            ws_dash.merge_cells(f"{col_start_letter}6:{col_end_letter}6")

            sub_cell = ws_dash[f"{col_start_letter}7"]
            sub_cell.value = card["sub"]
            sub_cell.font = Font(name="Calibri", size=8, italic=True, color="64748B")
            sub_cell.fill = card_body_fill
            sub_cell.alignment = Alignment(horizontal="center", vertical="center")
            sub_cell.border = thin_border
            ws_dash.merge_cells(f"{col_start_letter}7:{col_end_letter}7")

        # Sheet 2: Data Sources for Charts
        ws_data = wb.create_sheet(title="Chart_Data")
        ws_data.views.sheetView[0].showGridLines = True

        ws_data.append(["Period", "Bookings", "Revenue (PHP)"])
        for m_row in chart_trend:
            ws_data.append(list(m_row))

        for col in range(1, 4):
            cell = ws_data.cell(row=1, column=col)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")

        # Top Vehicles in Chart_Data
        ws_data.cell(row=1, column=5, value="Vehicle")
        ws_data.cell(row=1, column=6, value="Revenue (PHP)")
        ws_data.cell(row=1, column=5).font = Font(bold=True, color="FFFFFF")
        ws_data.cell(row=1, column=6).font = Font(bold=True, color="FFFFFF")
        ws_data.cell(row=1, column=5).fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        ws_data.cell(row=1, column=6).fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")

        for r_idx, tv in enumerate(top_vehs, start=2):
            ws_data.cell(row=r_idx, column=5, value=f"{tv['brand']} {tv['model']} ({tv['plate_number']})")
            ws_data.cell(row=r_idx, column=6, value=float(tv['revenue'] or 0))

        # Add Native Charts to Executive Summary
        has_trend = len(chart_trend) > 0
        has_vehs = len(top_vehs) > 0

        if has_trend and has_vehs:
            # Symmetrical Side-by-Side Top Row (Line Chart at A9, Pie Chart at G9)
            line_chart = LineChart()
            line_chart.title = "Revenue Trend"
            line_chart.style = 13
            line_chart.y_axis.title = "Revenue (PHP)"
            line_chart.x_axis.title = "Period"
            line_chart.width = 15.5
            line_chart.height = 11

            rev_data_ref = Reference(ws_data, min_col=3, min_row=1, max_row=len(chart_trend)+1)
            cats_ref = Reference(ws_data, min_col=1, min_row=2, max_row=len(chart_trend)+1)
            line_chart.add_data(rev_data_ref, titles_from_data=True)
            line_chart.set_categories(cats_ref)
            ws_dash.add_chart(line_chart, "A9")

            pie_chart = PieChart()
            pie_chart.title = "Top Vehicles by Revenue"
            pie_chart.width = 15.5
            pie_chart.height = 11

            pie_data = Reference(ws_data, min_col=6, min_row=1, max_row=len(top_vehs)+1)
            pie_cats = Reference(ws_data, min_col=5, min_row=2, max_row=len(top_vehs)+1)
            pie_chart.add_data(pie_data, titles_from_data=True)
            pie_chart.set_categories(pie_cats)
            ws_dash.add_chart(pie_chart, "G9")

            # Balanced Full-Width Bottom Row (Bar Chart at A26)
            bar_chart = BarChart()
            bar_chart.type = "col"
            bar_chart.style = 10
            bar_chart.title = "Bookings Detail"
            bar_chart.y_axis.title = "Number of Bookings"
            bar_chart.x_axis.title = "Period"
            bar_chart.width = 31.5
            bar_chart.height = 11

            b_data_ref = Reference(ws_data, min_col=2, min_row=1, max_row=len(chart_trend)+1)
            bar_chart.add_data(b_data_ref, titles_from_data=True)
            bar_chart.set_categories(cats_ref)
            ws_dash.add_chart(bar_chart, "A26")

        elif has_trend and not has_vehs:
            line_chart = LineChart()
            line_chart.title = "Revenue Trend"
            line_chart.style = 13
            line_chart.y_axis.title = "Revenue (PHP)"
            line_chart.x_axis.title = "Period"
            line_chart.width = 31.5
            line_chart.height = 11

            rev_data_ref = Reference(ws_data, min_col=3, min_row=1, max_row=len(chart_trend)+1)
            cats_ref = Reference(ws_data, min_col=1, min_row=2, max_row=len(chart_trend)+1)
            line_chart.add_data(rev_data_ref, titles_from_data=True)
            line_chart.set_categories(cats_ref)
            ws_dash.add_chart(line_chart, "A9")

            bar_chart = BarChart()
            bar_chart.type = "col"
            bar_chart.style = 10
            bar_chart.title = "Bookings Detail"
            bar_chart.y_axis.title = "Number of Bookings"
            bar_chart.x_axis.title = "Period"
            bar_chart.width = 31.5
            bar_chart.height = 11

            b_data_ref = Reference(ws_data, min_col=2, min_row=1, max_row=len(chart_trend)+1)
            bar_chart.add_data(b_data_ref, titles_from_data=True)
            bar_chart.set_categories(cats_ref)
            ws_dash.add_chart(bar_chart, "A26")

        elif not has_trend and has_vehs:
            pie_chart = PieChart()
            pie_chart.title = "Top Vehicles by Revenue"
            pie_chart.width = 20
            pie_chart.height = 12

            pie_data = Reference(ws_data, min_col=6, min_row=1, max_row=len(top_vehs)+1)
            pie_cats = Reference(ws_data, min_col=5, min_row=2, max_row=len(top_vehs)+1)
            pie_chart.add_data(pie_data, titles_from_data=True)
            pie_chart.set_categories(pie_cats)
            ws_dash.add_chart(pie_chart, "A9")

        # Sheet 3: Full Bookings List
        ws_bks = wb.create_sheet(title="All Bookings")
        ws_bks.views.sheetView[0].showGridLines = True
        ws_bks.append(["Booking ID", "Customer Name", "Phone", "Vehicle", "Plate Number", "Start Date", "End Date", "Total Price (PHP)", "Status", "Payment Status"])
        for col in range(1, 11):
            cell = ws_bks.cell(row=1, column=col)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")

        for b in bookings_list:
            ws_bks.append([
                b['id'], b['customer_name'], b['customer_phone'] or 'N/A',
                f"{b['brand']} {b['model']}", b['plate_number'],
                str(b['start_date']), str(b['end_date']),
                float(b['total_price'] or 0), b['status'], b['payment_status']
            ])

        # Sheet 4: Expenses Log
        ws_exp = wb.create_sheet(title="Expenses & Maintenance")
        ws_exp.views.sheetView[0].showGridLines = True
        ws_exp.append(["Date", "Vehicle", "Plate Number", "Expense Type", "Amount (PHP)", "Description", "Recorded By"])
        for col in range(1, 8):
            cell = ws_exp.cell(row=1, column=col)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")

        for e in expenses_list:
            ws_exp.append([
                str(e['expense_date']), f"{e['brand']} {e['model']}", e['plate_number'] or 'N/A',
                e['expense_type'], float(e['amount'] or 0), e['description'] or '', e['recorder_name'] or 'N/A'
            ])

        for ws in [ws_dash, ws_data, ws_bks, ws_exp]:
            # Page Orientation & Print Setup (Landscape A4 with Auto-Fit)
            ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
            ws.page_setup.paperSize = ws.PAPERSIZE_A4
            ws.page_setup.fitToWidth = 1
            ws.page_setup.fitToHeight = 0
            if ws == ws_dash:
                for c_idx in range(1, 13):
                    col_letter = get_column_letter(c_idx)
                    ws.column_dimensions[col_letter].width = 14
            else:
                for col in ws.columns:
                    max_len = 0
                    for cell in col:
                        v_str = str(cell.value or '')
                        if len(v_str) > max_len and len(v_str) < 50:
                            max_len = len(v_str)
                    col_letter = get_column_letter(col[0].column)
                    ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)

        resp = send_file(
            out,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=report_filename
        )
        resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
        return resp

    except Exception as e:
        print(f"Error generating Excel report: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/bookings/<int:booking_id>/receipt', methods=['GET'])
@app.route('/api/bookings/<int:booking_id>/receipt', methods=['GET'])
def download_receipt(booking_id):

    """Generate and download a PDF receipt for a booking."""

    try:

        cur = get_cursor()

        

        # 1. Fetch Booking

        cur.execute("SELECT * FROM bookings WHERE id = %s", (booking_id,))

        booking = cur.fetchone()

        if not booking:

            return jsonify({"error": "Booking not found"}), 404

            

        booking_dict = dict(booking)

        

        # 2. Fetch User
        cur.execute("SELECT full_name, email, phone FROM users WHERE id = %s", (booking_dict['user_id'],))
        user = cur.fetchone()
        user_dict = dict(user) if user else {"full_name": "Valued Customer", "email": "N/A"}

        # 3. Fetch Vehicle
        cur.execute("SELECT brand, model, plate_number, daily_rate FROM vehicles WHERE id = %s", (booking_dict['vehicle_id'],))
        vehicle = cur.fetchone()
        vehicle_dict = dict(vehicle) if vehicle else {"brand": "Unknown", "model": "Vehicle", "plate_number": "N/A"}

        # 3b. Fetch Payment Details
        extension_id = request.args.get('extension_id', type=int)
        try:
            cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS extension_id INTEGER")
            cur.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()")
            get_db().commit()
        except Exception:
            try: get_db().rollback()
            except Exception: pass
        cur = get_cursor()

        # Approved extensions (each one gets its own separate receipt)
        approved_exts = []
        try:
            cur.execute("""
                SELECT * FROM booking_extensions
                WHERE booking_id = %s AND status = 'approved'
                ORDER BY created_at ASC, id ASC
            """, (booking_id,))
            approved_exts = [dict(r) for r in (cur.fetchall() or [])]
        except Exception:
            try: get_db().rollback()
            except Exception: pass
            cur = get_cursor()

        if extension_id:
            ext = next((e for e in approved_exts if int(e['id']) == int(extension_id)), None)
            if not ext:
                return jsonify({"error": "Extension receipt not found"}), 404
            ext_idx = approved_exts.index(ext) + 1
            cur.execute("SELECT method, reference_number, amount, status, created_at FROM payments WHERE extension_id = %s ORDER BY id DESC LIMIT 1", (extension_id,))
            p_row = cur.fetchone()
            ext_payment = dict(p_row) if p_row else {
                'method': ext.get('payment_method'),
                'reference_number': ext.get('reference_number') or f"EXT-{extension_id}",
                'amount': ext.get('extension_price'), 'status': 'Completed'
            }
            from utils.pdf_generator import generate_extension_pdf
            ext_pdf = generate_extension_pdf(booking_dict, user_dict, vehicle_dict, ext, ext_payment, ext_idx)
            return send_file(
                io.BytesIO(ext_pdf),
                mimetype='application/pdf',
                as_attachment=False,
                download_name=f'Autoride_Receipt_{booking_id}_Extension_{ext_idx}.pdf'
            )

        cur.execute("""
            SELECT method, reference_number, amount, status 
            FROM payments 
            WHERE booking_id = %s AND extension_id IS NULL
            ORDER BY id DESC LIMIT 1
        """, (booking_id,))
        payment = cur.fetchone()
        payment_dict = dict(payment) if payment else None

        # Original booking receipt excludes extension charges (each extension has its own receipt)
        if approved_exts:
            ext_total = sum(float(e.get('extension_price') or 0) for e in approved_exts)
            booking_dict['total_price'] = max(0.0, float(booking_dict.get('total_price') or 0) - ext_total)
            booking_dict['amount_paid'] = max(0.0, float(booking_dict.get('amount_paid') or 0) - ext_total)
            booking_dict['end_date'] = approved_exts[0].get('original_end_date') or booking_dict.get('end_date')

        # 4. Generate PDF
        pdf_content = generate_booking_pdf(booking_dict, user_dict, vehicle_dict, payment_dict)

        

        return send_file(

            io.BytesIO(pdf_content),

            mimetype='application/pdf',

            as_attachment=False,

            download_name=f'Autoride_Receipt_{booking_id}.pdf'

        )

        

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/reports/top-vehicles', methods=['GET'])
@app.route('/api/reports/top-vehicles', methods=['GET'])
def report_top_vehicles():

    """Top 5 most-rented vehicles with booking count and total revenue."""

    admin_id = request.args.get('admin_id')

    try:

        cur = get_cursor()

        

        # Determine location filter

        location_filter = None

        if admin_id:

            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (admin_id,))

            adm = cur.fetchone()

            if adm and adm['role'] == 'admin' and adm['assigned_location']:

                location_filter = adm['assigned_location']



        query = """

            SELECT CONCAT(v.brand, ' ', v.model) AS vehicle_name,

                   COUNT(b.id) AS total_bookings,

                   COALESCE(SUM(b.total_price), 0) AS total_revenue

            FROM bookings b

            JOIN vehicles v ON b.vehicle_id = v.id

        """

        params = []

        if location_filter:

            query += " WHERE v.location = %s "

            params.append(location_filter)

            

        query += """

            GROUP BY v.id, v.brand, v.model

            ORDER BY total_bookings DESC

            LIMIT 5

        """

        

        cur.execute(query, tuple(params))

        rows = cur.fetchall()

        vehicles = []

        for r in rows:

            d = dict(r)

            d['total_revenue'] = float(d['total_revenue'])

            vehicles.append(d)



        return jsonify({"vehicles": vehicles}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()





@app.route('/support', methods=['POST'])
@app.route('/api/support', methods=['POST'])
def submit_support():

    data = request.json

    name = data.get('name')

    email = data.get('email', '') 

    subject = data.get('subject')

    message = data.get('message')

    

    if not all([name, subject, message]):

        return jsonify({"error": "Missing required support fields"}), 400

    name = str(name).strip()[:50]
    email = str(email or '').strip()[:100]
    subject = str(subject).strip()[:150]
    message = str(message).strip()[:2000]

    try:

        cur = get_cursor()

        cur.execute("""

            INSERT INTO contact_queries (name, email, subject, message, status, is_read)

            VALUES (%s, %s, %s, %s, 'pending', FALSE)

        """, (name, email, subject, message))

        commit_db()

        return jsonify({"message": "Support ticket submitted successfully."}), 201

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/admin/support', methods=['GET'])
@app.route('/api/admin/support', methods=['GET'])
def get_all_support_tickets():

    try:

        cur = get_cursor()

        cur.execute("SELECT * FROM contact_queries ORDER BY created_at DESC")

        tickets = cur.fetchall()

        result = [dict(t) for t in tickets]

        return jsonify(result), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/admin/support/<int:ticket_id>', methods=['PUT'])
@app.route('/api/admin/support/<int:ticket_id>', methods=['PUT'])
def resolve_support_ticket(ticket_id):
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}

    reply = str(data.get('admin_reply', '') or '').strip()[:2000]

    status = str(data.get('status', 'resolved') or 'resolved').strip()
    allowed_ticket_statuses = ['open', 'in_progress', 'resolved', 'closed', 'Open', 'In Progress', 'Resolved', 'Closed']
    if status not in allowed_ticket_statuses:
        return jsonify({"error": f"Invalid ticket status. Allowed: {', '.join(allowed_ticket_statuses)}"}), 400

    try:

        cur = get_cursor()

        cur.execute("""

            UPDATE contact_queries 

            SET admin_reply = %s, status = %s, is_read = TRUE, updated_at = CURRENT_TIMESTAMP

            WHERE id = %s

        """, (reply, status, ticket_id))

        commit_db()

        return jsonify({"message": "Ticket resolved successfully."}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/admin/instructions', methods=['GET', 'POST'])
@app.route('/api/admin/instructions', methods=['GET', 'POST'])
def manage_instructions():

    try:

        cur = get_cursor()

        if request.method == 'POST':

            data = request.json

            instruction = data.get('instruction')

            

            if instruction:

                cur.execute("INSERT INTO pickup_instructions (icon, title, description) VALUES ('check', 'Requirement', %s)", (instruction,))

                commit_db()

                return jsonify({"message": "Instruction added"}), 201

            return jsonify({"error": "instruction text required"}), 400

        else:

            cur.execute("SELECT id, description as instruction_text, TRUE as is_active FROM pickup_instructions ORDER BY id DESC")

            instructions = cur.fetchall()

            return jsonify([dict(i) for i in instructions]), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()

@app.route('/admin/instructions/<int:instruction_id>', methods=['DELETE'])
@app.route('/api/admin/instructions/<int:instruction_id>', methods=['DELETE'])
def delete_instruction(instruction_id):
    try:
        cur = get_cursor()
        cur.execute("DELETE FROM pickup_instructions WHERE id = %s", (instruction_id,))
        commit_db()
        return jsonify({"message": "Instruction deleted successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()
# ============================================================
# NEWSLETTER & PROMO BROADCAST SYSTEM
# ============================================================

@app.route('/newsletter/toggle', methods=['GET', 'POST'])
@app.route('/api/newsletter/toggle', methods=['GET', 'POST'])
def handle_newsletter_toggle():
    """Get or update customer visibility toggle for newsletter & privileges."""
    try:
        cur = get_cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS settings (key VARCHAR(100) PRIMARY KEY, value TEXT, description TEXT)")

        if request.method == 'POST':
            data = request.json or {}
            enabled = bool(data.get('enabled', True))
            val_str = 'true' if enabled else 'false'
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES ('enable_newsletter', %s, 'Enable or disable newsletter on customer app')
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (val_str,))
            commit_db()
            return jsonify({"message": f"Newsletter visibility updated to {val_str}", "enabled": enabled}), 200

        # GET method
        cur.execute("SELECT value FROM settings WHERE key = 'enable_newsletter' LIMIT 1")
        row = cur.fetchone()
        if not row:
            cur.execute("""
                INSERT INTO settings (key, value, description)
                VALUES ('enable_newsletter', 'true', 'Enable or disable newsletter on customer app')
                ON CONFLICT (key) DO NOTHING
            """)
            commit_db()
            enabled = True
        else:
            enabled = (str(row['value']).strip().lower() != 'false')

        return jsonify({"enabled": enabled}), 200
    except Exception as e:
        return jsonify({"error": str(e), "enabled": True}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/newsletters', methods=['GET'])
@app.route('/api/newsletters', methods=['GET'])
def get_newsletters():
    """Public endpoint to fetch all active newsletters and promos for customer feed."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, title, category, promo_code, discount_percent, content, banner_url, is_active, created_by, created_at
            FROM newsletters
            WHERE is_active = TRUE
            ORDER BY created_at DESC
        """)
        rows = cur.fetchall()
        newsletters = []
        for r in rows:
            item = dict(r)
            if item.get('created_at'):
                item['created_at'] = item['created_at'].isoformat()
            newsletters.append(item)
        return jsonify({"newsletters": newsletters}), 200
    except Exception as e:
        return jsonify({"error": str(e), "newsletters": []}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/newsletter/status', methods=['GET'])
@app.route('/api/newsletter/status', methods=['GET'])
def get_newsletter_status():
    """Check subscription status for a given email or user_id."""
    email = (request.args.get('email') or '').strip().lower()
    user_id = request.args.get('user_id')
    if not email and not user_id:
        return jsonify({"subscribed": False, "status": "none", "email": ""}), 200

    try:
        cur = get_cursor()
        sub = None
        if email:
            cur.execute("SELECT id, email, status, created_at FROM subscribers WHERE LOWER(email) = %s LIMIT 1", (email,))
            sub = cur.fetchone()
        if not sub and user_id:
            try:
                cur.execute("SELECT id, email, status, created_at FROM subscribers WHERE user_id = %s LIMIT 1", (int(user_id),))
                sub = cur.fetchone()
            except:
                pass

        is_subbed = bool(sub and sub.get('status') == 'active')
        return jsonify({
            "subscribed": is_subbed,
            "status": sub['status'] if sub else 'none',
            "email": sub['email'] if sub else email
        }), 200
    except Exception as e:
        return jsonify({"error": str(e), "subscribed": False}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/newsletter', methods=['POST'])
@app.route('/api/newsletter', methods=['POST'])
def subscribe_newsletter():
    """Subscribe or re-activate customer newsletter subscription."""
    data = request.json or {}
    email = (data.get('email') or '').strip().lower()
    user_id = data.get('user_id')

    if not email or '@' not in email:
        return jsonify({"error": "Valid email address is required"}), 400

    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS user_id INTEGER")
        cur.execute("ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'active'")
        cur.execute("""
            INSERT INTO subscribers (email, user_id, status)
            VALUES (%s, %s, 'active')
            ON CONFLICT (email) DO UPDATE SET status = 'active', user_id = COALESCE(EXCLUDED.user_id, subscribers.user_id)
        """, (email, user_id if user_id else None))
        commit_db()
        return jsonify({"message": "Subscribed successfully! Welcome to Autoride Privileges.", "subscribed": True, "email": email}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/newsletter/unsubscribe', methods=['POST'])
@app.route('/api/newsletter/unsubscribe', methods=['POST'])
def unsubscribe_newsletter():
    """Unsubscribe customer from newsletter."""
    data = request.json or {}
    email = (data.get('email') or '').strip().lower()
    user_id = data.get('user_id')

    if not email and not user_id:
        return jsonify({"error": "Email or user_id required"}), 400

    try:
        cur = get_cursor()
        if email:
            cur.execute("UPDATE subscribers SET status = 'unsubscribed' WHERE LOWER(email) = %s", (email,))
        elif user_id:
            cur.execute("UPDATE subscribers SET status = 'unsubscribed' WHERE user_id = %s", (int(user_id),))
        commit_db()
        return jsonify({"message": "Unsubscribed successfully", "subscribed": False}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


# --- Admin Newsletter Endpoints ---

@app.route('/admin/newsletters', methods=['GET'])
@app.route('/api/admin/newsletters', methods=['GET'])
def admin_get_newsletters():
    """Admin endpoint to view all newsletters (active and inactive)."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, title, category, promo_code, discount_percent, content, banner_url, is_active, created_by, created_at
            FROM newsletters
            ORDER BY created_at DESC
        """)
        rows = cur.fetchall()
        newsletters = []
        for r in rows:
            item = dict(r)
            if item.get('created_at'):
                item['created_at'] = item['created_at'].isoformat()
            newsletters.append(item)
        return jsonify({"newsletters": newsletters}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/newsletters', methods=['POST'])
@app.route('/api/admin/newsletters', methods=['POST'])
def admin_create_newsletter():
    """Admin endpoint to create and broadcast a new newsletter / promotion."""
    data = request.json or {}
    title = (data.get('title') or '').strip()
    category = (data.get('category') or 'Announcements').strip()
    promo_code = (data.get('promo_code') or '').strip().upper() or None
    discount_percent = data.get('discount_percent')
    content = (data.get('content') or '').strip()
    banner_url = (data.get('banner_url') or '').strip() or None
    created_by = (data.get('created_by') or 'Admin').strip()
    broadcast_notif = bool(data.get('broadcast_notification', True))

    if not title or not content:
        return jsonify({"error": "Title and content are required"}), 400
    if len(title) > 80:
        return jsonify({"error": "Title cannot exceed 80 characters"}), 400
    if len(content) > 1000:
        return jsonify({"error": "Content cannot exceed 1000 characters"}), 400
    if promo_code and len(promo_code) > 15:
        return jsonify({"error": "Promo code cannot exceed 15 characters"}), 400
    if discount_val is not None and (discount_val < 1 or discount_val > 90):
        return jsonify({"error": "Discount must be between 1 and 90 percent"}), 400

    discount_val = None
    if discount_percent is not None and str(discount_percent).strip() != '':
        try:
            discount_val = int(discount_percent)
        except:
            discount_val = None

    try:
        cur = get_cursor()
        cur.execute("""
            INSERT INTO newsletters (title, category, promo_code, discount_percent, content, banner_url, is_active, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s)
            RETURNING id, created_at
        """, (title, category, promo_code, discount_val, content, banner_url, created_by))
        new_row = cur.fetchone()
        newsletter_id = new_row['id']

        # If broadcast notification requested, notify all active customer users
        if broadcast_notif:
            try:
                cur.execute("SELECT id FROM users WHERE role = 'customer' OR role IS NULL")
                user_rows = cur.fetchall()
                notif_title = f"📢 {title}"
                notif_msg = f"{category}: {content[:100]}..." if len(content) > 100 else content
                if promo_code:
                    notif_msg += f" (Code: {promo_code})"
                for u in user_rows:
                    cur.execute("""
                        INSERT INTO notifications (user_id, admin_id, title, message, type)
                        VALUES (%s, NULL, %s, %s, 'newsletter')
                    """, (u['id'], notif_title, notif_msg))
            except Exception as ne:
                print(f"[Newsletter] Broadcast notification notice: {ne}")

        commit_db()
        return jsonify({"message": "Newsletter published and broadcasted successfully!", "id": newsletter_id}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/newsletters/<int:id>', methods=['DELETE'])
@app.route('/api/admin/newsletters/<int:id>', methods=['DELETE'])
def admin_delete_newsletter(id):
    """Admin endpoint to delete a newsletter."""
    try:
        cur = get_cursor()
        cur.execute("DELETE FROM newsletters WHERE id = %s", (id,))
        commit_db()
        return jsonify({"message": "Newsletter deleted successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/subscribers', methods=['GET'])
@app.route('/api/admin/subscribers', methods=['GET'])
def admin_get_subscribers():
    """Admin endpoint to view audience of newsletter subscribers."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT s.id, s.email, s.user_id, s.status, s.created_at,
                   COALESCE(u.full_name, CONCAT(u.first_name, ' ', u.last_name)) as user_name, u.phone as user_phone
            FROM subscribers s
            LEFT JOIN users u ON s.user_id = u.id
            ORDER BY s.created_at DESC
        """)
        rows = cur.fetchall()
        subscribers = []
        active_count = 0
        unsub_count = 0
        for r in rows:
            item = dict(r)
            if item.get('created_at'):
                item['created_at'] = item['created_at'].isoformat()
            if item.get('status') == 'active':
                active_count += 1
            else:
                unsub_count += 1
            subscribers.append(item)
        return jsonify({
            "subscribers": subscribers,
            "total": len(subscribers),
            "active_count": active_count,
            "unsubscribed_count": unsub_count
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/admin/subscribers/<int:id>', methods=['DELETE'])
@app.route('/api/admin/subscribers/<int:id>', methods=['DELETE'])
def admin_delete_subscriber(id):
    """Admin endpoint to remove a subscriber."""
    try:
        cur = get_cursor()
        cur.execute("DELETE FROM subscribers WHERE id = %s", (id,))
        commit_db()
        return jsonify({"message": "Subscriber removed successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


# ============================================================
# DATABASE ARCHIVING & SYSTEM MAINTENANCE
# ============================================================

@app.route('/admin/bookings/archived', methods=['GET'])
@app.route('/api/admin/bookings/archived', methods=['GET'])
def get_archived_bookings():
    """Admin endpoint to fetch all archived bookings with pagination and filters."""
    try:
        page = max(1, request.args.get('page', 1, type=int))
        page_size = min(100, max(5, request.args.get('page_size', 15, type=int)))
        search = (request.args.get('search') or '').strip()
        status_filter = (request.args.get('status') or '').strip()
        date_from = (request.args.get('date_from') or '').strip()
        date_to = (request.args.get('date_to') or '').strip()

        offset = (page - 1) * page_size
        cur = get_cursor()

        where_clauses = ["COALESCE(b.is_archived, FALSE) = TRUE"]
        params = []

        if status_filter and status_filter.lower() != 'all':
            where_clauses.append("LOWER(b.status) = LOWER(%s)")
            params.append(status_filter)

        if search:
            where_clauses.append("""
                (CAST(b.id AS TEXT) ILIKE %s OR 
                 u.full_name ILIKE %s OR 
                 u.email ILIKE %s OR 
                 v.brand ILIKE %s OR 
                 v.model ILIKE %s OR 
                 v.plate_number ILIKE %s OR
                 b.reference_num ILIKE %s)
            """)
            term = f"%{search}%"
            params.extend([term, term, term, term, term, term, term])

        if date_from:
            where_clauses.append("b.start_date >= %s")
            params.append(date_from)
        if date_to:
            where_clauses.append("b.end_date <= %s")
            params.append(date_to)

        where_sql = " WHERE " + " AND ".join(where_clauses)

        count_sql = f"""
            SELECT COUNT(*) as total
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN vehicles v ON b.vehicle_id = v.id
            {where_sql}
        """
        cur.execute(count_sql, tuple(params))
        total_count = cur.fetchone()['total']
        total_pages = (total_count + page_size - 1) // page_size if total_count > 0 else 1

        query = f"""
            SELECT b.id, b.user_id, COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                   CONCAT(v.brand, ' ', v.model, ' (', v.plate_number, ')') AS car,
                   v.plate_number, v.vehicle_image,
                   b.start_date, b.end_date, b.start_time, b.end_time,
                   b.total_price, b.status, b.payment_status, b.payment_type,
                   b.amount_paid, b.balance_amount,
                   b.pickup_location, b.dispatch_location, b.rental_type, b.addons,
                   COALESCE(b.is_archived, FALSE) AS is_archived,
                   CAST(b.archived_at AS TEXT) AS archived_at,
                   b.archived_by, b.archive_reason,
                   CAST(b.completed_at AS TEXT) AS completed_at,
                   CAST(b.cancelled_at AS TEXT) AS cancelled_at
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN vehicles v ON b.vehicle_id = v.id
            {where_sql}
            ORDER BY COALESCE(b.archived_at, b.end_date, b.completed_at) DESC
            LIMIT %s OFFSET %s
        """
        fetch_params = list(params) + [page_size, offset]
        cur.execute(query, tuple(fetch_params))
        rows = [dict(r) for r in cur.fetchall()]

        for r in rows:
            if r.get('start_date'): r['start_date'] = str(r['start_date'])
            if r.get('end_date'): r['end_date'] = str(r['end_date'])

        return jsonify({
            "bookings": rows,
            "total": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages
        }), 200
    except Exception as e:
        return jsonify({"error": str(e), "bookings": [], "total": 0}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/bookings/<int:id>/archive', methods=['POST'])
@app.route('/api/admin/bookings/<int:id>/archive', methods=['POST'])
def archive_booking(id):
    """Archive an individual booking."""
    data = request.json or {}
    reason = (data.get('reason') or 'Archived by Administrator').strip()
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("SELECT id, status, is_archived FROM bookings WHERE id = %s", (id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{id} not found"}), 404

        allowed_statuses = ['Completed', 'Cancelled', 'No Show', 'Rejected']
        override = data.get('force', False)
        if b['status'] not in allowed_statuses and not override:
            return jsonify({"error": f"Only finished bookings ({', '.join(allowed_statuses)}) can be archived."}), 400

        cur.execute("""
            UPDATE bookings
            SET is_archived = TRUE,
                archived_at = NOW(),
                archived_by = %s,
                archive_reason = %s
            WHERE id = %s
        """, (admin_name, reason, id))
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='ARCHIVE_BOOKING',
            target_type='BOOKING',
            target_id=str(id),
            details=f"Archived booking #{id} (Status: {b['status']}). Reason: {reason}"
        )

        return jsonify({"success": True, "message": f"Booking #{id} has been archived successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/bookings/<int:id>/unarchive', methods=['POST'])
@app.route('/api/admin/bookings/<int:id>/unarchive', methods=['POST'])
def unarchive_booking(id):
    """Restore an archived booking back to active list."""
    data = request.json or {}
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("SELECT id, status, is_archived FROM bookings WHERE id = %s", (id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{id} not found"}), 404

        cur.execute("""
            UPDATE bookings
            SET is_archived = FALSE,
                archived_at = NULL,
                archive_reason = NULL
            WHERE id = %s
        """, (id,))
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='RESTORE_BOOKING',
            target_type='BOOKING',
            target_id=str(id),
            details=f"Restored archived booking #{id} back to active list"
        )

        return jsonify({"success": True, "message": f"Booking #{id} has been restored successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/bookings/batch-archive', methods=['POST'])
@app.route('/api/admin/bookings/batch-archive', methods=['POST'])
def batch_archive_bookings():
    """Batch archive completed and cancelled bookings older than N days."""
    data = request.json or {}
    older_than_days = data.get('older_than_days', 30)
    statuses = data.get('statuses', ['Completed', 'Cancelled', 'No Show'])
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        days = int(older_than_days)
    except:
        days = 30

    try:
        cur = get_cursor()
        status_placeholders = ", ".join(["%s"] * len(statuses))
        params = list(statuses)

        if days > 0:
            query = f"""
                UPDATE bookings
                SET is_archived = TRUE,
                    archived_at = NOW(),
                    archived_by = %s,
                    archive_reason = %s
                WHERE COALESCE(is_archived, FALSE) = FALSE
                  AND status IN ({status_placeholders})
                  AND (
                    (end_date IS NOT NULL AND end_date < CURRENT_DATE - INTERVAL '{days} days') OR
                    (completed_at IS NOT NULL AND completed_at < NOW() - INTERVAL '{days} days') OR
                    (cancelled_at IS NOT NULL AND cancelled_at < NOW() - INTERVAL '{days} days')
                  )
                RETURNING id;
            """
            exec_params = [admin_name, f"Batch archived (> {days} days old)"] + params
        else:
            query = f"""
                UPDATE bookings
                SET is_archived = TRUE,
                    archived_at = NOW(),
                    archived_by = %s,
                    archive_reason = %s
                WHERE COALESCE(is_archived, FALSE) = FALSE
                  AND status IN ({status_placeholders})
                RETURNING id;
            """
            exec_params = [admin_name, "Batch archived (all finished bookings)"] + params

        cur.execute(query, tuple(exec_params))
        archived_ids = [r['id'] for r in cur.fetchall()]
        archived_count = len(archived_ids)
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='BATCH_ARCHIVE_BOOKINGS',
            target_type='BOOKINGS',
            target_id=f"{archived_count} items",
            details=f"Batch archived {archived_count} bookings older than {days} days"
        )

        return jsonify({
            "success": True,
            "archived_count": archived_count,
            "message": f"Successfully archived {archived_count} finished booking(s)."
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/bookings/<int:id>/permanent', methods=['DELETE'])
@app.route('/api/admin/bookings/<int:id>/permanent', methods=['DELETE'])
def permanently_delete_booking(id):
    """Permanently delete an archived booking and cascade related dependent logs."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("SELECT id, status, is_archived FROM bookings WHERE id = %s", (id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{id} not found"}), 404

        if not b['is_archived']:
            return jsonify({"error": "Only archived bookings can be permanently deleted."}), 400

        # Cascade dependent entries safely
        cur.execute("DELETE FROM booking_penalties WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM booking_extensions WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM booking_conflicts WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM vehicle_inspections WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM split_payments WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM reviews WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM payments WHERE booking_id = %s", (id,))
        cur.execute("DELETE FROM bookings WHERE id = %s", (id,))
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='PERMANENT_DELETE_BOOKING',
            target_type='BOOKING',
            target_id=str(id),
            details=f"Permanently purged archived booking #{id} from database"
        )

        return jsonify({"success": True, "message": f"Booking #{id} permanently purged."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/maintenance/stats', methods=['GET'])
@app.route('/api/admin/maintenance/stats', methods=['GET'])
def get_maintenance_stats():
    """Admin endpoint to fetch database storage metrics and archive opportunities."""
    try:
        cur = get_cursor()

        # 1. Bookings breakdown
        cur.execute("SELECT COUNT(*) as total FROM bookings")
        total_b = cur.fetchone()['total']
        cur.execute("SELECT COUNT(*) as active FROM bookings WHERE COALESCE(is_archived, FALSE) = FALSE")
        active_b = cur.fetchone()['active']
        cur.execute("SELECT COUNT(*) as archived FROM bookings WHERE COALESCE(is_archived, FALSE) = TRUE")
        archived_b = cur.fetchone()['archived']
        
        cur.execute("""
            SELECT COUNT(*) as eligible_30d 
            FROM bookings 
            WHERE COALESCE(is_archived, FALSE) = FALSE
              AND status IN ('Completed', 'Cancelled', 'No Show')
              AND (
                (end_date IS NOT NULL AND end_date < CURRENT_DATE - INTERVAL '30 days') OR
                (completed_at IS NOT NULL AND completed_at < NOW() - INTERVAL '30 days') OR
                (cancelled_at IS NOT NULL AND cancelled_at < NOW() - INTERVAL '30 days')
              )
        """)
        eligible_30d = cur.fetchone()['eligible_30d']

        cur.execute("""
            SELECT COUNT(*) as eligible_60d 
            FROM bookings 
            WHERE COALESCE(is_archived, FALSE) = FALSE
              AND status IN ('Completed', 'Cancelled', 'No Show')
              AND (
                (end_date IS NOT NULL AND end_date < CURRENT_DATE - INTERVAL '60 days') OR
                (completed_at IS NOT NULL AND completed_at < NOW() - INTERVAL '60 days') OR
                (cancelled_at IS NOT NULL AND cancelled_at < NOW() - INTERVAL '60 days')
              )
        """)
        eligible_60d = cur.fetchone()['eligible_60d']

        # 2. Activity logs breakdown
        cur.execute("SELECT COUNT(*) as total FROM activity_logs")
        total_logs = cur.fetchone()['total']
        cur.execute("SELECT COUNT(*) as count FROM activity_logs WHERE created_at < NOW() - INTERVAL '30 days'")
        logs_30d = cur.fetchone()['count']
        cur.execute("SELECT COUNT(*) as count FROM activity_logs WHERE created_at < NOW() - INTERVAL '60 days'")
        logs_60d = cur.fetchone()['count']

        # 3. Notifications breakdown
        cur.execute("SELECT COUNT(*) as total FROM notifications")
        total_notifs = cur.fetchone()['total']
        cur.execute("SELECT COUNT(*) as count FROM notifications WHERE is_read = TRUE AND created_at < NOW() - INTERVAL '30 days'")
        read_notifs_30d = cur.fetchone()['count']

        # 4. Chat messages breakdown
        cur.execute("SELECT COUNT(*) as total FROM chat_messages")
        total_chats = cur.fetchone()['total']
        cur.execute("SELECT COUNT(*) as count FROM chat_messages WHERE created_at < NOW() - INTERVAL '60 days'")
        chats_60d = cur.fetchone()['count']

        return jsonify({
            "bookings": {
                "total": total_b,
                "active": active_b,
                "archived": archived_b,
                "eligible_30d": eligible_30d,
                "eligible_60d": eligible_60d
            },
            "activity_logs": {
                "total": total_logs,
                "older_than_30d": logs_30d,
                "older_than_60d": logs_60d
            },
            "notifications": {
                "total": total_notifs,
                "read_older_than_30d": read_notifs_30d
            },
            "chat_messages": {
                "total": total_chats,
                "older_than_60d": chats_60d
            }
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/maintenance/cleanup-logs', methods=['POST'])
@app.route('/api/admin/maintenance/cleanup-logs', methods=['POST'])
def cleanup_activity_logs():
    """Admin endpoint to clean up audit activity logs older than N days."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.json or {}
    days = max(7, data.get('older_than_days', 30))
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("DELETE FROM activity_logs WHERE created_at < NOW() - (%s * INTERVAL '1 day')", (int(days),))
        deleted_count = cur.rowcount
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='CLEANUP_ACTIVITY_LOGS',
            target_type='MAINTENANCE',
            target_id=f"{deleted_count} logs",
            details=f"Cleaned up {deleted_count} activity logs older than {days} days"
        )

        return jsonify({
            "success": True,
            "deleted_count": deleted_count,
            "message": f"Successfully deleted {deleted_count} activity log entries older than {days} days."
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/maintenance/cleanup-notifications', methods=['POST'])
@app.route('/api/admin/maintenance/cleanup-notifications', methods=['POST'])
def cleanup_notifications():
    """Admin endpoint to purge read notifications older than N days."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.json or {}
    days = max(7, data.get('older_than_days', 30))
    only_read = data.get('only_read', True)
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        if only_read:
            cur.execute("DELETE FROM notifications WHERE created_at < NOW() - (%s * INTERVAL '1 day') AND is_read = TRUE", (int(days),))
        else:
            cur.execute("DELETE FROM notifications WHERE created_at < NOW() - (%s * INTERVAL '1 day')", (int(days),))
        deleted_count = cur.rowcount
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='CLEANUP_NOTIFICATIONS',
            target_type='MAINTENANCE',
            target_id=f"{deleted_count} notifs",
            details=f"Purged {deleted_count} read notifications older than {days} days"
        )

        return jsonify({
            "success": True,
            "deleted_count": deleted_count,
            "message": f"Successfully purged {deleted_count} read notifications older than {days} days."
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/maintenance/cleanup-chats', methods=['POST'])
@app.route('/api/admin/maintenance/cleanup-chats', methods=['POST'])
def cleanup_chat_messages():
    """Admin endpoint to archive/clean support chats older than N days."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.json or {}
    days = max(14, data.get('older_than_days', 60))
    admin_name = (data.get('admin_name') or 'Admin').strip()
    admin_id = data.get('admin_id')

    try:
        cur = get_cursor()
        cur.execute("DELETE FROM chat_messages WHERE created_at < NOW() - (%s * INTERVAL '1 day')", (int(days),))
        deleted_count = cur.rowcount
        commit_db()

        log_activity(
            admin_id=admin_id or 0,
            admin_name=admin_name,
            action='CLEANUP_CHATS',
            target_type='MAINTENANCE',
            target_id=f"{deleted_count} chats",
            details=f"Cleaned up {deleted_count} support messages older than {days} days"
        )

        return jsonify({
            "success": True,
            "deleted_count": deleted_count,
            "message": f"Successfully cleaned {deleted_count} support messages older than {days} days."
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/maintenance/export/<string:data_type>', methods=['GET'])
@app.route('/api/admin/maintenance/export/<string:data_type>', methods=['GET'])
def export_maintenance_data(data_type):
    """Admin endpoint to download JSON export backup of archived items or logs."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    if data_type not in ['archived_bookings', 'activity_logs', 'notifications']:
        return jsonify({"error": "Invalid export type. Options: archived_bookings, activity_logs, notifications"}), 400

    import json
    from flask import Response
    from datetime import datetime

    try:
        cur = get_cursor()
        data = []
        if data_type == 'archived_bookings':
            cur.execute("""
                SELECT b.id, b.user_id, COALESCE(u.full_name, b.customer_name, 'Customer') AS customer_name, u.email AS customer_email,
                       CONCAT(v.brand, ' ', v.model, ' (', v.plate_number, ')') AS car,
                       b.start_date, b.end_date, b.total_price, b.status, b.payment_status,
                       b.pickup_location, b.dispatch_location, b.rental_type, b.addons,
                       b.is_archived, b.archived_at, b.archived_by, b.archive_reason
                FROM bookings b
                LEFT JOIN users u ON b.user_id = u.id
                LEFT JOIN vehicles v ON b.vehicle_id = v.id
                WHERE COALESCE(b.is_archived, FALSE) = TRUE
                ORDER BY b.id DESC
            """)
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                for k, val in r.items():
                    if hasattr(val, 'isoformat'): r[k] = val.isoformat()
                    elif hasattr(val, '__str__') and type(val).__name__ in ['Decimal', 'date', 'datetime']: r[k] = str(val)
            data = rows

        elif data_type == 'activity_logs':
            cur.execute("SELECT * FROM activity_logs ORDER BY id DESC LIMIT 5000")
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                if r.get('created_at') and hasattr(r['created_at'], 'isoformat'):
                    r['created_at'] = r['created_at'].isoformat()
            data = rows

        elif data_type == 'notifications':
            cur.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT 5000")
            rows = [dict(r) for r in cur.fetchall()]
            for r in rows:
                if r.get('created_at') and hasattr(r['created_at'], 'isoformat'):
                    r['created_at'] = r['created_at'].isoformat()
            data = rows
        else:
            return jsonify({"error": "Invalid export type. Options: archived_bookings, activity_logs, notifications"}), 400

        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"autoride_{data_type}_backup_{ts}.json"
        json_output = json.dumps(data, indent=2, default=str)
        return Response(
            json_output,
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment;filename={filename}"}
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()







# --- Admin Verification Endpoints ---



@app.route('/admin/pending-verifications', methods=['GET'])
@app.route('/api/admin/pending-verifications', methods=['GET'])
def get_pending_verifications():

    try:

        cur = get_cursor()

        # Ensure license detail columns exist
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_number VARCHAR(50)")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_expiry DATE")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS license_type VARCHAR(50)")
        commit_db()

        # is_verified = 1 means pending review
        cur.execute("""
            SELECT id, full_name, email, phone,
                   license_image_url AS license_image,
                   license_number, license_expiry, license_type,
                   is_verified
            FROM users
            WHERE license_image_url IS NOT NULL AND is_verified = 1
              AND COALESCE(role, 'user') NOT IN ('admin', 'super_admin', 'superadmin', 'staff', 'consignor')
            ORDER BY id DESC
        """)

        users = cur.fetchall()

        result = []
        for u in users:
            d = dict(u)
            if d.get('license_expiry'):
                d['license_expiry'] = str(d['license_expiry'])
            result.append(d)

        return jsonify(result), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



@app.route('/admin/verify-user', methods=['POST'])
@app.route('/api/admin/verify-user', methods=['POST'])
def verify_user():
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}

    user_id = data.get('user_id')

    status = data.get('status') # 1 for Approve, 2 for Reject

    if not user_id or status is None:

        return jsonify({"error": "user_id and status are required"}), 400

    try:
        user_id = int(user_id)
        status = int(status)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id or status type"}), 400

    if status not in (0, 1, 2):
        return jsonify({"error": "Status must be 1 (Approve), 2 (Reject), or 0"}), 400

    try:

        cur = get_cursor()

        cur.execute("UPDATE users SET is_verified = %s WHERE id = %s", (status, user_id))
        commit_db()

        # Send notifications & stamp force_logout_at if approved
        if status in [1, 2]:
            try:
                notification_service.notify_user(
                    user_id,
                    "License Approved",
                    "Your driver's license has been verified! You can now book vehicles on Autoride.",
                    'license_approved'
                )
                cur.execute("UPDATE users SET force_logout_at = NOW() WHERE id = %s", (user_id,))
                commit_db()
            except Exception as _ne:
                print(f"WARN verify_user notification failed: {_ne}")
        elif status == 0:
            try:
                notification_service.notify_user(
                    user_id,
                    "License Rejected",
                    "Your driver's license was not approved. Please re-upload a valid document through the app.",
                    'license_rejected'
                )
            except Exception as _ne:
                print(f"WARN verify_user rejection notification failed: {_ne}")

        return jsonify({"message": f"User status updated to {status}"}), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()



# ==================== CHATBOT API ====================

import re as _re



CHATBOT_FAQ = [

    {

        "keywords": ["hi", "hello", "hey", "good morning", "good afternoon", "good evening", "kumusta", "musta"],

        "response": "Hello!  Welcome to Autoride! I'm your virtual assistant. I can help you with:\n\n- Booking a vehicle\n- Pricing & rates\n- Requirements & documents\n- Cancellation policy\n- Payment methods\n- Driver services\n\nWhat would you like to know?"

    },

    {

        "keywords": ["how to book", "booking", "rent", "reserve", "paano mag book", "pano mag rent", "how to rent"],

        "response": " **How to Book a Vehicle:**\n\n1. Browse our vehicle catalog on the homepage\n2. Click on the vehicle you want\n3. Select your rental dates (start & end)\n4. Choose pickup & return locations\n5. Select add-ons (driver, insurance, etc.)\n6. Review the total and proceed to checkout\n7. Complete payment to confirm your booking!\n\nNeed help with a specific step?"

    },

    {

        "keywords": ["price", "rate", "cost", "how much", "magkano", "presyo", "fee", "pricing", "daily rate"],

        "response": " **Pricing Information:**\n\nOur rates vary by vehicle type:\n- **Cars**  Starting at PHP1,500/day\n- **SUVs**  Starting at PHP2,500/day\n- **Vans**  Starting at PHP3,000/day\n- **Trucks**  Starting at PHP3,500/day\n\nRates include basic insurance. Add-ons like a professional driver (+PHP500/day) are available.\n\nYou can see exact pricing on each vehicle's detail page!"

    },

    {

        "keywords": ["requirement", "document", "need to bring", "valid id", "license", "ano kailangan", "requirements"],

        "response": " **Requirements for Renting:**\n\n1. **Valid Government ID** (Driver's License, Passport, or National ID)\n2. **Proof of Address** (Utility bill or bank statement)\n3. **Valid Driver's License** (if self-drive)\n4. **Security Deposit** (varies per vehicle)\n5. Must be **21 years or older**\n\nFor corporate rentals, additional documents may be needed. Contact support for details!"

    },

    {

        "keywords": ["cancel", "cancellation", "refund", "change booking", "reschedule", "cancel booking", "pano mag cancel"],

        "response": " **Cancellation & Refund Policy:**\n\n- **Free cancellation** if done 48+ hours before pickup\n- **50% refund** if cancelled 24-48 hours before\n- **No refund** if cancelled less than 24 hours before\n- **Rescheduling** is free if done 24+ hours before\n\nTo cancel or reschedule, go to your Dashboard -> My Bookings -> select the booking -> Cancel/Reschedule."

    },

    {

        "keywords": ["payment", "pay", "gcash", "maya", "credit card", "bayad", "paano magbayad", "payment method", "downpayment", "down payment", "deposit", "20%"],

        "response": "💳 **Payment & Downpayment Policy:**\n\n- **20% Downpayment:** A minimum 20% downpayment (reservation deposit) is required to confirm and secure your booking.\n- **Full Balance Payment:** The remaining 80% balance must be paid in full upon physical vehicle pickup or delivery before vehicle keys are handed over.\n- **Accepted Methods:** GCash, Maya, Credit/Debit Cards (via PayMongo), and Cash / OTC upon vehicle release.\n\nYou will receive an official digital receipt immediately upon payment confirmation."

    },

    {

        "keywords": ["driver", "chauffeur", "may driver", "with driver", "hire driver", "professional driver"],

        "response": " **Driver Services:**\n\nYes! We offer professional drivers as an add-on:\n\n- **Cost:** Additional PHP500/day\n- **Licensed & verified** professional drivers\n- **Available for all vehicle types**\n- Select the 'With Driver' option during booking\n\nOur drivers are thoroughly vetted, licensed, and experienced. Perfect for long trips or if you prefer not to drive!"

    },

    {

        "keywords": ["insurance", "coverage", "accident", "damage", "protection"],

        "response": " **Insurance & Coverage:**\n\n- **Basic Insurance**  Included free with every rental\n- **Premium Insurance**  Available as add-on for comprehensive coverage\n- Covers collision damage, theft, and third-party liability\n- Deductible may apply for certain claims\n\nWe recommend premium insurance for peace of mind on longer trips!"

    },

    {

        "keywords": ["pickup", "location", "where", "saan", "branch", "drop off", "return", "delivery"],

        "response": " **Pickup & Return Locations:**\n\nYou set your preferred pickup and return locations during booking:\n- Enter your **Province, Municipality, and Barangay**\n- Separate pickup and return locations are supported\n- Delivery to your location may be available\n\nExact availability depends on vehicles in your area."

    },

    {

        "keywords": ["register", "sign up", "create account", "gawa account", "account"],

        "response": " **Creating an Account:**\n\n1. Click **Register** on the top right\n2. Enter your full name, email, and password\n3. Verify your email address\n4. Complete your profile with contact info\n5. You're ready to book!\n\nYou can also sign in with Google for faster access."

    },

    {

        "keywords": ["tutorial", "guide", "how to use", "how to book", "paano gamitin", "paano mag-book", "step by step", "how does it work", "get started", "beginners", "new user", "first time"],

        "response": " **How to Use Autoride \u2014 Step-by-Step Guide:**\n\n**Step 1: Create an Account**\n\u2022 Register with your Name, Gmail, and Password\n\u2022 Verify your email with the 6-digit code sent to you\n\u2022 Or use **Sign in with Google** for instant access\n\n**Step 2: Complete Your Profile**\n\u2022 Go to **Profile** and fill in your contact info\n\u2022 Upload your **Driver's License** (front and back photo)\n\u2022 Add emergency contact details\n\u2022 Wait for verification approval\n\n**Step 3: Browse Vehicles**\n\u2022 Go to **Browse Cars** or the Vehicles page\n\u2022 Filter by type: Sedan, SUV, Van, Pickup\n\u2022 Search by name or location\n\u2022 Tap any car to see details, photos, specs, and pricing\n\n**Step 4: Book a Vehicle**\n\u2022 Select your **start and end dates**\n\u2022 Choose pickup and dropoff location\n\u2022 Review your booking summary\n\u2022 Click **Confirm Booking**\n\n**Step 5: Pay for Your Booking**\n\u2022 Choose: GCash, Maya, Credit Card, Bank Transfer, or Cash\n\u2022 Complete payment instructions\n\u2022 You will receive a **booking confirmation email**\n\n**Step 6: Manage Your Booking**\n\u2022 Track your booking in the **My Bookings** tab\n\u2022 View booking status in real-time\n\u2022 Cancel or request support if needed\n\n Need help? Use **Live Chat** or check our **Support** page!"

    },

    {

        "keywords": ["forgot password", "reset password", "can't login", "hindi makapasok", "password reset"],

        "response": " **Password Reset:**\n\nIf you forgot your password:\n1. Go to the Login page\n2. Click 'Forgot Password'\n3. Enter your registered email\n4. Check your inbox for the reset link\n5. Set a new password\n\nStill can't access your account? Submit a support ticket and we'll help!"

    },

    {

        "keywords": ["contact", "phone", "email", "support", "help", "customer service", "tulong"],

        "response": " **Contact Us:**\n\n- **Support Page:** Visit our Support page to submit a ticket\n- **Response Time:** Within 24 hours\n- **Live Chat:** You're using it right now! \n\nFor urgent concerns, submit a support ticket with subject 'URGENT' and we'll prioritize your request."

    },

    {

        "keywords": ["promo", "coupon", "discount", "code", "voucher", "sale"],

        "response": " **Promos & Discounts:**\n\nWe regularly offer promotional codes! Here's how to use one:\n1. Select your vehicle and set your dates\n2. In the booking form, find the **Promo Code** field\n3. Enter your code and click **Apply**\n4. The discount will be reflected in your total\n\nFollow us on social media for the latest promos!"

    },

    {

        "keywords": ["fuel", "gas", "gasoline", "diesel", "petrol", "fuel policy"],

        "response": " **Fuel Policy:**\n\n- Vehicles are provided with a **full tank**\n- Please return the vehicle with a **full tank**\n- If returned with less fuel, a refueling charge applies\n- Fuel type is listed on each vehicle's detail page (Petrol, Diesel, Hybrid, Electric)"

    },

    {

        "keywords": ["age", "minimum age", "how old", "edad", "age limit"],

        "response": " **Age Requirements:**\n\n- Minimum age: **21 years old**\n- Must have a valid driver's license (for self-drive)\n- Drivers under 25 may be subject to a young driver surcharge\n- No maximum age limit (valid license required)"

    },

    {

        "keywords": ["thank", "thanks", "salamat", "ok", "okay", "got it", "sige"],

        "response": "You're welcome!  Happy to help. If you have any more questions, just type away. Enjoy your ride with Autoride! "

    },

    {

        "keywords": ["apply driver", "become driver", "mag apply", "driver application"],

        "response": " **Apply as a Driver:**\n\n1. Click **Apply as Driver** on the homepage\n2. Fill in your full name, license number, and contact info\n3. Upload your driver's license document\n4. Submit your application\n5. Wait for admin approval (usually within 24-48 hours)\n\nOnce approved, you'll be able to accept driving assignments!"

    },

    {

        "keywords": ["status", "booking status", "where is", "track", "update"],

        "response": " **Check Your Booking Status:**\n\n1. Log in to your account\n2. Go to **Dashboard** (click your profile or the Dashboard link)\n3. Find your booking under **My Bookings**\n4. Status will show: Pending, Confirmed, Active, or Completed\n\nYou'll also receive email notifications for status changes!"

    }

]



def match_chatbot_intent(message):

    """Match user message against FAQ knowledge base using keyword scoring"""

    msg_lower = message.lower().strip()

    

    best_match = None

    best_score = 0

    

    for faq in CHATBOT_FAQ:

        score = 0

        for keyword in faq["keywords"]:

            if keyword in msg_lower:

                # Longer keyword matches are worth more

                score += len(keyword.split())

        

        if score > best_score:

            best_score = score

            best_match = faq

    

    if best_match and best_score > 0:

        return best_match["response"]

    

    # Default fallback

    return ("I'm not sure I understand that question. \n\nHere are some things I can help with:\n"

            "- **Booking**  How to rent a vehicle\n"

            "- **Pricing**  Rates and costs\n"

            "- **Requirements**  Documents needed\n"

            "- **Cancellation**  Refund policy\n"

            "- **Payment**  Payment methods\n"

            "- **Driver**  Hire a professional driver\n\n"

            "Or you can visit our **Support** page to submit a ticket for personalized assistance!")





@app.route('/chat', methods=['POST'])
@app.route('/api/chat', methods=['POST'])
def chat_endpoint():
    """Smart FAQ chatbot endpoint with Admin toggle controls."""
    data = request.json or {}
    message = str(data.get('message', '') or '').strip()[:1000]
    user_id = data.get('user_id', None)
    if user_id:
        try:
            user_id = int(user_id)
        except (ValueError, TypeError):
            user_id = None

    if not message:
        return jsonify({"error": "Message is required"}), 400

    # Check AI Assistant master toggles from settings
    try:
        cur_set = get_cursor()
        cur_set.execute("SELECT key, value FROM settings WHERE key IN ('ai_assistant_enabled', 'ai_assistant_autoreply_enabled', 'ai_assistant_fallback')")
        s_rows = cur_set.fetchall()
        s_map = {r['key']: r['value'] for r in s_rows}
        cur_set.close()
    except Exception as _se:
        s_map = {}

    ai_enabled = str(s_map.get('ai_assistant_enabled', 'true')).strip().lower() != 'false'
    ai_autoreply = str(s_map.get('ai_assistant_autoreply_enabled', 'true')).strip().lower() != 'false'
    fallback_msg = s_map.get('ai_assistant_fallback') or "I'm sorry, I didn't quite understand that. Please leave your message and our support team will get back to you!"

    if not ai_enabled:
        return jsonify({
            "response": "The AI Assistant is currently disabled. Please reach out to our Live Chat support team for assistance!",
            "matched": False,
            "disabled": True
        }), 200

    if not ai_autoreply:
        return jsonify({
            "response": "Our automated AI replies are temporarily paused. A support agent will assist you shortly.",
            "matched": False,
            "disabled": True
        }), 200

    # Try matching live chat FAQs first
    db_faq_reply = match_livechat_faq(message)
    if db_faq_reply:
        bot_response = db_faq_reply
    else:
        bot_response = match_chatbot_intent(message)
        # If still unmatched default fallback, check if custom fallback is set
        if bot_response == match_chatbot_intent("xyznonexistent"):
            bot_response = fallback_msg

    

    # Store chat messages in database (optional, graceful fail)
    try:
        cur = get_cursor()
        u_id = int(user_id) if user_id else 0
        cur.execute("""
            INSERT INTO chat_messages (sender_type, sender_id, receiver_type, receiver_id, message)
            VALUES ('user', %s, 'bot', 0, %s)
        """, (u_id, str(message)[:250]))
        cur.execute("""
            INSERT INTO chat_messages (sender_type, sender_id, receiver_type, receiver_id, message)
            VALUES ('bot', 0, 'user', %s, %s)
        """, (u_id, str(bot_response)[:250]))
        commit_db()
        cur.close()
    except Exception as e:
        # Don't fail the response if logging fails
        print(f"Chat log save skipped: {e}")

    

    return jsonify({

        "response": bot_response,

        "matched": bot_response != match_chatbot_intent("xyznonexistent")  # whether it matched an intent

    })







@app.route('/admin/login', methods=['POST'], strict_slashes=False)
@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    data = request.get_json(force=True, silent=True)

    if not data:
        return jsonify({"error": "No data received - check Content-Type"}), 400

    email = str(data.get('email') or '').strip().lower()[:100]

    password = str(data.get('password') or '').strip()

    if not email or not password:
        return jsonify({"error": "Missing email or password"}), 400

    if len(password) > 128:
        return jsonify({"error": "Password exceeds maximum length"}), 400

    try:

        cur = get_cursor()
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('super_admin', 'superadmin') AND is_verified != 2")
            commit_db()
        except Exception:
            pass

        # Only allow is_verified = 1 (Active)

        cur.execute("SELECT id, full_name, email, role, assigned_location, assigned_vehicle_id, assigned_vehicle_ids, password FROM users WHERE LOWER(email)=%s AND role IN ('admin', 'super_admin', 'superadmin', 'consignor')", (email,))
        admin_row = cur.fetchone()
        user = None
        if admin_row:
            stored = admin_row['password'] or ''
            try:
                pw_ok = bcrypt.checkpw(password.encode('utf-8'), stored.encode('utf-8'))
            except Exception:
                pw_ok = (stored == password)
                if pw_ok:
                    new_hash = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
                    cur.execute("UPDATE users SET password=%s WHERE id=%s", (new_hash, admin_row['id']))
                    commit_db()
            if pw_ok:
                user = admin_row

        if user:
            # Log activity
            log_activity(
                admin_id=user['id'],
                admin_name=user['full_name'],
                action='ADMIN_LOGIN',
                target_type='AUTH',
                details=f"Admin logged in from {request.remote_addr}"
            )

            return jsonify({
                "id": user['id'],
                "full_name": user['full_name'],
                "email": user.get('email') or email,
                "role": user['role'],
                "assigned_location": user['assigned_location'],
                "assigned_vehicle_id": user.get('assigned_vehicle_id'),
                "assigned_vehicle_ids": user.get('assigned_vehicle_ids')
            }), 200

        else:

            return jsonify({"error": "Invalid admin credentials or account disabled"}), 401

    except Exception as e:
        import traceback as _tb
        _err = _tb.format_exc()
        print(f'ERROR in admin_login: {_err}')
        return jsonify({'error': sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/me', methods=['GET'])
@app.route('/api/admin/me', methods=['GET'])
def get_admin_me():
    user_id = request.args.get('user_id') or request.args.get('requester_id')
    try:
        user_id = int(user_id) if user_id else None
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    if not user_id:
        return jsonify({"error": "user_id is required"}), 400

    try:
        cur = get_cursor()
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('super_admin', 'superadmin') AND is_verified != 2")
            commit_db()
        except Exception:
            pass

        cur.execute("""
            SELECT u.id, u.full_name, u.email, u.role, u.is_verified, u.assigned_location, 
                   u.assigned_vehicle_id, u.assigned_vehicle_ids,
                   v.name as assigned_vehicle_name, v.plate_number as assigned_vehicle_plate
            FROM users u
            LEFT JOIN vehicles v ON v.id = u.assigned_vehicle_id
            WHERE u.id = %s
        """, (user_id,))
        me = cur.fetchone()
        if not me:
            return jsonify({"error": "User not found"}), 404
        return jsonify(me), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/list', methods=['GET'])
@app.route('/api/admin/list', methods=['GET'])
def list_admins():

    requester_id = request.args.get('requester_id')
    try:
        requester_id = int(requester_id) if requester_id else None
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid requester_id"}), 400

    try:

        cur = get_cursor()
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('super_admin', 'superadmin') AND is_verified != 2")
            commit_db()
        except Exception:
            pass

        cur.execute("SELECT role FROM users WHERE id=%s", (requester_id,))

        requester = cur.fetchone()

        if not requester or requester['role'] not in ['super_admin', 'superadmin']:

            return jsonify({"error": "Unauthorized"}), 403



        cur.execute("""
            SELECT u.id, u.full_name, u.email, u.role, u.is_verified, u.assigned_location, u.assigned_vehicle_id, u.assigned_vehicle_ids,
                   v.name as assigned_vehicle_name, v.plate_number as assigned_vehicle_plate
            FROM users u
            LEFT JOIN vehicles v ON v.id = u.assigned_vehicle_id
            WHERE u.role IN ('admin', 'super_admin', 'superadmin', 'consignor')
            ORDER BY u.id DESC
        """)

        admins = cur.fetchall()

        return jsonify(admins), 200

    except Exception as e:

        return jsonify({"error": str(e)}), 400

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/update/<int:user_id>', methods=['PUT'])
@app.route('/api/admin/update/<int:user_id>', methods=['PUT'])
def update_admin(user_id):

    data = request.json

    requester_id = data.get('requester_id')

    name = data.get('name')

    email = data.get('email')

    password = data.get('password')

    role = data.get('role')
    if role and role not in ['admin', 'super_admin', 'consignor']:
        role = 'admin'

    assigned_location = data.get('assigned_location')
    assigned_vehicle_id = data.get('assigned_vehicle_id')
    assigned_vehicle_ids_raw = data.get('assigned_vehicle_ids')
    assigned_vehicle_ids_list = []
    if isinstance(assigned_vehicle_ids_raw, list):
        for _vid in assigned_vehicle_ids_raw:
            try: assigned_vehicle_ids_list.append(int(_vid))
            except (ValueError, TypeError): pass
    elif assigned_vehicle_ids_raw:
        for _vid in str(assigned_vehicle_ids_raw).split(','):
            try: assigned_vehicle_ids_list.append(int(_vid.strip()))
            except (ValueError, TypeError): pass
    
    if assigned_vehicle_ids_list:
        assigned_vehicle_ids = ','.join(str(x) for x in assigned_vehicle_ids_list)
        assigned_vehicle_id = assigned_vehicle_ids_list[0]
    else:
        try:
            assigned_vehicle_id = int(assigned_vehicle_id) if assigned_vehicle_id else None
            assigned_vehicle_ids = str(assigned_vehicle_id) if assigned_vehicle_id else None
        except (ValueError, TypeError):
            assigned_vehicle_id = None
            assigned_vehicle_ids = None

    if name is not None and len(str(name).strip()) > 50:
        return jsonify({"error": "Admin name cannot exceed 50 characters."}), 400
    if email is not None and (len(str(email).strip()) > 60 or (str(email).strip() and '@' not in str(email))):
        return jsonify({"error": "Admin email must be valid and max 60 characters."}), 400
    if password is not None and str(password).strip():
        if len(str(password)) < 6 or len(str(password)) > 64:
            return jsonify({"error": "Password must be between 6 and 64 characters."}), 400



    try:

        cur = get_cursor()
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('super_admin', 'superadmin') AND is_verified != 2")
            commit_db()
        except Exception:
            pass

        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))

        requester = cur.fetchone()

        if not requester or requester['role'] not in ['super_admin', 'superadmin']:

            return jsonify({"error": "Unauthorized"}), 403



        # Prevent editing super_admin accounts
        cur.execute("SELECT role FROM users WHERE id=%s", (user_id,))
        target = cur.fetchone()
        if target and target['role'] == 'super_admin':
            return jsonify({"error": "Super Admin accounts cannot be modified."}), 403


        # Split name into first/last for generated full_name column
        _admin_name_parts = (name or '').strip().split(' ', 1)
        _admin_first = _admin_name_parts[0] if _admin_name_parts else name
        _admin_last = _admin_name_parts[1] if len(_admin_name_parts) > 1 else ''

        if password:
            hashed_pw = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
            cur.execute("UPDATE users SET first_name=%s, last_name=%s, email=%s, password=%s, role=%s, assigned_location=%s, assigned_vehicle_id=%s, assigned_vehicle_ids=%s WHERE id=%s", (_admin_first, _admin_last, email, hashed_pw, role, assigned_location, assigned_vehicle_id, assigned_vehicle_ids, user_id))

        else:

            cur.execute("UPDATE users SET first_name=%s, last_name=%s, email=%s, role=%s, assigned_location=%s, assigned_vehicle_id=%s, assigned_vehicle_ids=%s WHERE id=%s", (_admin_first, _admin_last, email, role, assigned_location, assigned_vehicle_id, assigned_vehicle_ids, user_id))

        

        commit_db()



        # Log activity

        log_activity(

            admin_id=requester_id,

            admin_name=requester['full_name'] if 'full_name' in requester else 'Super Admin',

            action='UPDATE_STAFF',

            target_type='STAFF',

            target_id=str(user_id),

            details=f"Updated staff account: {name}"

        )



        return jsonify({"message": "Admin updated"}), 200

    except Exception as e:

        return jsonify({"error": str(e)}), 400

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/delete/<int:user_id>', methods=['DELETE'])
@app.route('/api/admin/delete/<int:user_id>', methods=['DELETE'])
def delete_admin(user_id):

    requester_id = request.args.get('requester_id')
    try:
        requester_id = int(requester_id) if requester_id else None
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid requester_id"}), 400

    try:

        cur = get_cursor()

        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))

        requester = cur.fetchone()

        if not requester or requester['role'] not in ['super_admin', 'superadmin']:

            return jsonify({"error": "Unauthorized"}), 403



        # Prevent deleting super_admin accounts
        cur.execute("SELECT role FROM users WHERE id=%s", (user_id,))
        target = cur.fetchone()
        if target and target['role'] == 'super_admin':
            return jsonify({"error": "Super Admin accounts cannot be deleted."}), 403


        cur.execute("DELETE FROM users WHERE id=%s AND id != %s", (user_id, requester_id))

        commit_db()



        # Log activity

        log_activity(

            admin_id=requester_id,

            admin_name=requester['full_name'] if 'full_name' in requester else 'Super Admin',

            action='DELETE_STAFF',

            target_type='STAFF',

            target_id=str(user_id),

            details=f"Deleted staff account ID: {user_id}"

        )



        return jsonify({"message": "Admin deleted"}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 400

    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/super-admin/update-profile', methods=['POST', 'PUT'])
@app.route('/api/admin/super-admin/update-profile', methods=['POST', 'PUT'])
def update_super_admin_profile():
    data = request.json or {}
    admin_id = data.get('admin_id') or data.get('user_id')
    current_password = str(data.get('current_password', '')).strip()[:128]
    new_email = str(data.get('email', '')).strip().lower()[:100]
    new_password = str(data.get('new_password', '')).strip()[:128]
    if new_password and (len(new_password) < 6 or len(new_password) > 64):
        return jsonify({"error": "New password must be between 6 and 64 characters."}), 400

    if not admin_id:
        return jsonify({"error": "Admin ID is required."}), 400
    if not current_password:
        return jsonify({"error": "Current password is required to save changes."}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, password, role, assigned_location FROM users WHERE id = %s", (admin_id,))
        admin = cur.fetchone()

        if not admin:
            return jsonify({"error": "Account not found."}), 404

        # STRICT ROLE CHECK: Super Admin only!
        if admin['role'] != 'super_admin':
            return jsonify({"error": "Unauthorized. Only Super Admin accounts can edit this profile."}), 403

        # Verify current password
        stored_pw = admin['password'] or ''
        try:
            pw_ok = bcrypt.checkpw(current_password.encode('utf-8'), stored_pw.encode('utf-8'))
        except Exception:
            pw_ok = (stored_pw == current_password)

        if not pw_ok:
            return jsonify({"error": "Current password is incorrect."}), 401

        if new_email and len(new_email) > 60:
            return jsonify({"error": "Email cannot exceed 60 characters."}), 400
        if new_password and (len(new_password) < 6 or len(new_password) > 64):
            return jsonify({"error": "New password must be between 6 and 64 characters."}), 400

        # If email is changing, validate format and ensure uniqueness across users
        if new_email and new_email != (admin['email'] or '').lower():
            import re
            if not re.match(r"[^@]+@[^@]+\.[^@]+", new_email):
                return jsonify({"error": "Invalid email address format."}), 400

            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s AND id != %s", (new_email, admin_id))
            conflict = cur.fetchone()
            if conflict:
                return jsonify({"error": "That email address is already in use by another user."}), 409

            cur.execute("UPDATE users SET email = %s WHERE id = %s", (new_email, admin_id))
            admin['email'] = new_email

        # If password is being changed
        if new_password:
            if len(new_password) < 6:
                return jsonify({"error": "New password must be at least 6 characters long."}), 400
            hashed_pw = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
            cur.execute("UPDATE users SET password = %s WHERE id = %s", (hashed_pw, admin_id))

        commit_db()

        log_activity(
            admin_id=admin['id'],
            admin_name=admin['full_name'] or 'Super Admin',
            action='UPDATE_SUPER_ADMIN_PROFILE',
            target_type='AUTH',
            target_id=str(admin['id']),
            details=f"Super Admin updated profile credentials (Email: {admin['email']})"
        )

        return jsonify({
            "success": True,
            "message": "Super Admin profile updated successfully.",
            "user": {
                "id": admin['id'],
                "full_name": admin['full_name'],
                "email": admin['email'],
                "role": admin['role'],
                "assigned_location": admin.get('assigned_location')
            }
        }), 200

    except Exception as e:
        print(f"[SuperAdminProfile] Error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/admin/status/<int:user_id>', methods=['PUT'])
@app.route('/api/admin/status/<int:user_id>', methods=['PUT'])
def toggle_admin_status(user_id):

    data = request.json

    requester_id = data.get('requester_id')

    new_status = data.get('status')
    target_status = 2 if int(new_status or 0) > 0 else 0

    try:

        cur = get_cursor()

        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))

        requester = cur.fetchone()

        if not requester or requester['role'] not in ['super_admin', 'superadmin']:

            return jsonify({"error": "Unauthorized"}), 403



        # Prevent toggling super_admin status
        cur.execute("SELECT role FROM users WHERE id=%s", (user_id,))
        target = cur.fetchone()
        if target and target['role'] == 'super_admin':
            return jsonify({"error": "Super Admin status cannot be changed."}), 403


        cur.execute("UPDATE users SET is_verified=%s WHERE id=%s AND id != %s", (target_status, user_id, requester_id))

        commit_db()



        # Log activity

        log_activity(

            admin_id=requester_id,

            admin_name=requester['full_name'] if 'full_name' in requester else 'Super Admin',

            action='TOGGLE_STAFF_STATUS',

            target_type='STAFF',

            target_id=str(user_id),

            details=f"Set staff ID {user_id} status to {'Active' if target_status > 0 else 'Disabled'}"

        )



        return jsonify({"message": "Status updated"}), 200

    except Exception as e:

        return jsonify({"error": str(e)}), 400

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/create', methods=['POST'])
@app.route('/api/admin/create', methods=['POST'])
def create_admin():

    data = request.json

    requester_id = data.get('requester_id') # Matches frontend

    name = (data.get('name') or '').strip()

    email = (data.get('email') or '').strip().lower()

    password = data.get('password') or ''

    role = data.get('role', 'admin')
    if role not in ['admin', 'super_admin', 'consignor']:
        role = 'admin'

    assigned_location = data.get('assigned_location')
    assigned_vehicle_id = data.get('assigned_vehicle_id')
    assigned_vehicle_ids_raw = data.get('assigned_vehicle_ids')
    assigned_vehicle_ids_list = []
    if isinstance(assigned_vehicle_ids_raw, list):
        for _vid in assigned_vehicle_ids_raw:
            try: assigned_vehicle_ids_list.append(int(_vid))
            except (ValueError, TypeError): pass
    elif assigned_vehicle_ids_raw:
        for _vid in str(assigned_vehicle_ids_raw).split(','):
            try: assigned_vehicle_ids_list.append(int(_vid.strip()))
            except (ValueError, TypeError): pass
    
    if assigned_vehicle_ids_list:
        assigned_vehicle_ids = ','.join(str(x) for x in assigned_vehicle_ids_list)
        assigned_vehicle_id = assigned_vehicle_ids_list[0]
    else:
        try:
            assigned_vehicle_id = int(assigned_vehicle_id) if assigned_vehicle_id else None
            assigned_vehicle_ids = str(assigned_vehicle_id) if assigned_vehicle_id else None
        except (ValueError, TypeError):
            assigned_vehicle_id = None
            assigned_vehicle_ids = None

    if not name or len(name) > 50:
        return jsonify({"error": "Admin name is required (max 50 characters)."}), 400
    if not email or len(email) > 60 or '@' not in email:
        return jsonify({"error": "Valid admin email is required (max 60 characters)."}), 400
    if len(password) < 6 or len(password) > 64:
        return jsonify({"error": "Password must be between 6 and 64 characters."}), 400



    try:

        cur = get_cursor()
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_id INT")
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_vehicle_ids TEXT")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('admin', 'super_admin', 'superadmin', 'consignor') AND is_verified = 1")
            cur.execute("UPDATE users SET is_verified = 2 WHERE role IN ('super_admin', 'superadmin') AND is_verified != 2")
            commit_db()
        except Exception:
            pass

        # Verify requester is Super Admin

        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))

        requester = cur.fetchone()

        if not requester or requester['role'] not in ['super_admin', 'superadmin']:

            return jsonify({"error": "Unauthorized. Only Super Admin can create admin accounts."}), 403



        hashed_pw = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        # Split name into first/last for generated full_name column
        _admin_name_parts = (name or '').strip().split(' ', 1)
        _admin_first = _admin_name_parts[0] if _admin_name_parts else name
        _admin_last = _admin_name_parts[1] if len(_admin_name_parts) > 1 else ''
        cur.execute("""
            INSERT INTO users (first_name, last_name, email, password, role, assigned_location, assigned_vehicle_id, assigned_vehicle_ids, is_email_verified, is_verified)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, True, 1)
            RETURNING id
        """, (_admin_first, _admin_last, email, hashed_pw, role, assigned_location, assigned_vehicle_id, assigned_vehicle_ids))

        new_id = cur.fetchone()['id']

        commit_db()



        # Log activity

        log_activity(

            admin_id=requester_id,

            admin_name=requester['full_name'] if requester and 'full_name' in requester else 'Super Admin',

            action='CREATE_STAFF',

            target_type='STAFF',

            target_id=str(new_id),

            details=f"Created {role} account: {name} ({email})"

        )



        return jsonify({"message": f"Admin account created for {name}"}), 201

    except Exception as e:

        error_msg = str(e)

        if "unique constraint" in error_msg.lower() and "email" in error_msg.lower():

            return jsonify({"error": "This email is already in use. Please use a different one."}), 400

        return jsonify({"error": error_msg}), 400

    finally:

        if 'cur' in locals(): cur.close()





@app.route('/vehicles', methods=['GET'], strict_slashes=False)
@app.route('/api/vehicles', methods=['GET'])
def get_vehicles():

    try:

        cur = get_cursor()

        cur.execute("SELECT * FROM vehicles ORDER BY id DESC")

        data = cur.fetchall()

        # Batch-fetch all vehicle gallery images in 1 query (eliminates N+1 pool contention)
        images_by_vehicle = {}
        try:
            cur.execute("SELECT id, vehicle_id, image_path FROM vehicle_images ORDER BY order_index ASC, id ASC")
        except Exception:
            cur.execute("SELECT id, vehicle_id, image_path FROM vehicle_images ORDER BY id ASC")

        for img in (cur.fetchall() or []):
            img_dict = dict(img)
            vid = img_dict.pop('vehicle_id', None)
            if vid is not None:
                images_by_vehicle.setdefault(vid, []).append(img_dict)

        vehicles = []

        for v in data:

            v_dict = {k: (float(val) if hasattr(val, '__float__') and not isinstance(val, (int, bool, float)) else (str(val) if hasattr(val, 'isoformat') else val)) for k, val in dict(v).items()}

            v_dict['gallery_details'] = images_by_vehicle.get(v_dict.get('id'), [])

            vehicles.append(v_dict)

        return jsonify(vehicles), 200

    except Exception as e:

        import traceback

        print(f"ERROR in get_vehicles: {traceback.format_exc()}")

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



def _ensure_location_exists(cur, location_name):
    """
    Ensures that a vehicle branch/location exists in the locations table.
    If not, it auto-registers it so that it appears in System Settings > Branches.
    Supports both dict and tuple cursors.
    """
    if not location_name:
        return None
    loc_clean = str(location_name).strip()
    if not loc_clean:
        return None
    loc_lower = loc_clean.lower()
    if loc_lower in ('other', 'specify custom location', 'specify custom location...', 'n/a', 'none', 'select branch', 'choose branch'):
        return None

    try:
        cur.execute("SELECT location_id, id, name FROM locations WHERE LOWER(TRIM(name)) = LOWER(TRIM(%s)) LIMIT 1", (loc_clean,))
        existing = cur.fetchone()
        if existing:
            if isinstance(existing, dict):
                return existing.get('location_id') or existing.get('id')
            return existing[0] if len(existing) > 0 and existing[0] else (existing[1] if len(existing) > 1 else None)

        if ',' in loc_clean:
            parts = [p.strip() for p in loc_clean.split(',') if p.strip()]
            municipality = parts[0][:40] if len(parts) > 0 else loc_clean[:40]
            province = parts[1][:40] if len(parts) > 1 else loc_clean[:40]
        else:
            municipality = loc_clean[:40]
            province = loc_clean[:40]

        cur.execute("""
            INSERT INTO locations (name, province, municipality, barangay, delivery_fee)
            VALUES (%s, %s, %s, '', 0.00)
            RETURNING location_id, id
        """, (loc_clean[:60], province, municipality))
        row = cur.fetchone()
        if not row:
            return None
        if isinstance(row, dict):
            new_id = row.get('location_id') or row.get('id')
            has_id = bool(row.get('id'))
        else:
            new_id = row[0] or (row[1] if len(row) > 1 else None)
            has_id = bool(len(row) > 1 and row[1])
        if not has_id and new_id:
            try:
                cur.execute("UPDATE locations SET id = %s WHERE location_id = %s", (new_id, new_id))
            except Exception:
                pass
        return new_id
    except Exception as e:
        print(f"Warning in _ensure_location_exists for '{loc_clean}': {e}")
        return None


@app.route('/vehicles', methods=['POST'])
@app.route('/api/vehicles', methods=['POST'])
def add_vehicle():
    # Support both JSON and FormData
    if request.is_json:
        data = request.json
    else:
        data = request.form
    try:
        cur = get_cursor()
        # Ensure vehicle monitoring columns exist
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS color VARCHAR(50) DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS mileage_type VARCHAR(20) DEFAULT 'limited'")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS mileage_km_per_day INT DEFAULT 250")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS year_model INT DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS odometer INT DEFAULT 0")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS fuel_level VARCHAR(20) DEFAULT 'Full Tank'")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS next_service_schedule DATE DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS lto_expiry_date DATE DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS gps_device_token TEXT DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS gps_device_name VARCHAR(100) DEFAULT NULL")
        
        color = str(data.get('color') or '').strip()[:50] or None
        mileage_type = 'unlimited' if str(data.get('mileage_type') or 'limited').strip().lower() == 'unlimited' else 'limited'
        fuel_level = str(data.get('fuel_level') or 'Full Tank').strip()[:20]
        year_model_raw = data.get('year_model')
        year_model = None
        if year_model_raw is not None and str(year_model_raw).strip() != '':
            try:
                ym_int = int(year_model_raw)
                if 1950 <= ym_int <= 2030:
                    year_model = ym_int
            except (ValueError, TypeError):
                pass
        plate = (data.get('plate_number') or '').strip().upper()
        if not plate or len(plate) > 8:
            return jsonify({"error": "Plate number is required and cannot exceed 8 characters"}), 400
        if color and len(color) > 30:
            return jsonify({"error": "Color cannot exceed 30 characters"}), 400
        mileage_type = data.get('mileage_type') or 'limited'
        mileage_km_per_day = data.get('mileage_km_per_day') or 250
        year_model = data.get('year_model') or None
        odometer = data.get('odometer') or 0
        fuel_level = data.get('fuel_level') or 'Full Tank'
        next_service_schedule = data.get('next_service_schedule') or None
        lto_expiry_date = data.get('lto_expiry_date') or None
        gps_device_token = (data.get('gps_device_token') or '').strip() or None
        gps_device_name = (data.get('gps_device_name') or '').strip() or None

        # Sanitize seats & daily_rate
        seats_raw = data.get('seats')
        seats = None
        if seats_raw is not None and str(seats_raw).strip():
            digits = ''.join(c for c in str(seats_raw) if c.isdigit())
            seats = int(digits) if digits else None

        daily_rate_raw = data.get('daily_rate')
        daily_rate = None
        if daily_rate_raw is not None and str(daily_rate_raw).strip():
            dr_str = str(daily_rate_raw).replace('PHP', '').replace('Php', '').replace('₱', '').replace('/day', '').replace('/DAY', '').replace(',', '').strip()
            try:
                daily_rate = float(dr_str)
            except Exception:
                daily_rate = None

        # Handle image upload if file provided
        vehicle_image = data.get('vehicle_image', '')
        if 'gallery' in request.files:
            files = request.files.getlist('gallery')[:10]
            if files and files[0].filename:
                file = files[0]
                if is_allowed_image(file):
                    try:
                        file.seek(0, 2)
                        f_sz = file.tell()
                        file.seek(0)
                        if f_sz <= 15 * 1024 * 1024:
                            filename = 'vehicle_' + str(int(__import__('time').time())) + '_' + secure_filename(file.filename)
                            file_data = file.read()
                            supabase.storage.from_('uploads').upload(path=filename, file=file_data, file_options={"content-type": file.content_type})
                            vehicle_image = supabase.storage.from_('uploads').get_public_url(filename)
                    except Exception:
                        pass
        # Auto-register location in locations table so it connects to System Settings Branches
        if data.get('location'):
            _ensure_location_exists(cur, data.get('location'))

        cur.execute(
            "INSERT INTO vehicles (brand, model, plate_number, vehicle_type, transmission, fuel_type, seats, location, status, daily_rate, vehicle_image, color, mileage_type, mileage_km_per_day, year_model, odometer, fuel_level, next_service_schedule, lto_expiry_date, gps_device_token, gps_device_name) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (data.get('brand'), data.get('model'), data.get('plate_number'), data.get('vehicle_type'),
             data.get('transmission'), data.get('fuel_type'), seats, data.get('location'),
             data.get('status', 'Available'), daily_rate, vehicle_image, color, mileage_type, mileage_km_per_day, year_model,
             odometer, fuel_level, next_service_schedule, lto_expiry_date, gps_device_token, gps_device_name)
        )
        new_id = cur.fetchone()['id']
        # Handle additional gallery files
        if 'gallery' in request.files:
            files = request.files.getlist('gallery')[:10]
            for i, f in enumerate(files):
                if f and f.filename and is_allowed_image(f):
                    try:
                        f.seek(0, 2)
                        f_sz = f.tell()
                        f.seek(0)
                        if f_sz <= 15 * 1024 * 1024:
                            fname = 'gallery_' + str(new_id) + '_' + str(i) + '_' + secure_filename(f.filename)
                            fdata = f.read()
                            supabase.storage.from_('uploads').upload(path=fname, file=fdata, file_options={"content-type": f.content_type})
                            img_url = supabase.storage.from_('uploads').get_public_url(fname)
                            cur.execute("INSERT INTO vehicle_images (vehicle_id, image_path, order_index) VALUES (%s, %s, %s)", (new_id, img_url, i))
                    except Exception:
                        pass
        commit_db()
        return jsonify({"message": "Vehicle added", "id": new_id}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/vehicles/<int:vehicle_id>', methods=['PUT'])
@app.route('/vehicles/<int:vehicle_id>/', methods=['PUT'])
@app.route('/api/vehicles/<int:vehicle_id>', methods=['PUT'])
@app.route('/api/vehicles/<int:vehicle_id>/', methods=['PUT'])
def update_vehicle(vehicle_id):
    # Support both JSON and FormData
    if request.is_json:
        data = request.json
    else:
        data = request.form
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS color VARCHAR(50) DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS mileage_type VARCHAR(20) DEFAULT 'limited'")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS mileage_km_per_day INT DEFAULT 250")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS year_model INT DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS odometer INT DEFAULT 0")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS fuel_level VARCHAR(20) DEFAULT 'Full Tank'")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS next_service_schedule DATE DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS lto_expiry_date DATE DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS gps_device_token TEXT DEFAULT NULL")
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS gps_device_name VARCHAR(100) DEFAULT NULL")
        
        color = str(data.get('color') or '').strip()[:50] or None
        mileage_type = 'unlimited' if str(data.get('mileage_type') or 'limited').strip().lower() == 'unlimited' else 'limited'
        mileage_km_per_day = data.get('mileage_km_per_day') or 250
        year_model_raw = data.get('year_model')
        year_model = None
        if year_model_raw is not None and str(year_model_raw).strip() != '':
            try:
                ym_int = int(year_model_raw)
                if 1950 <= ym_int <= 2030:
                    year_model = ym_int
            except (ValueError, TypeError):
                pass
        odometer = data.get('odometer') or 0
        fuel_level = data.get('fuel_level') or 'Full Tank'
        next_service_schedule = data.get('next_service_schedule') or None
        lto_expiry_date = data.get('lto_expiry_date') or None
        gps_device_token = (data.get('gps_device_token') or '').strip() or None
        gps_device_name = (data.get('gps_device_name') or '').strip() or None

        # Sanitize seats & daily_rate
        seats_raw = data.get('seats')
        seats = None
        if seats_raw is not None and str(seats_raw).strip():
            digits = ''.join(c for c in str(seats_raw) if c.isdigit())
            seats = int(digits) if digits else None

        daily_rate_raw = data.get('daily_rate')
        daily_rate = None
        if daily_rate_raw is not None and str(daily_rate_raw).strip():
            dr_str = str(daily_rate_raw).replace('PHP', '').replace('Php', '').replace('₱', '').replace('/day', '').replace('/DAY', '').replace(',', '').strip()
            try:
                daily_rate = float(dr_str)
            except Exception:
                daily_rate = None

        # Fetch existing vehicle_image from DB so it's preserved if no new photo is uploaded
        cur.execute("SELECT vehicle_image FROM vehicles WHERE id = %s", (vehicle_id,))
        existing = cur.fetchone()
        vehicle_image = existing['vehicle_image'] if existing else ''
        # Override with form-provided value if explicitly set (non-empty)
        form_image = data.get('vehicle_image', '')
        if form_image:
            vehicle_image = form_image
        if 'gallery' in request.files:
            files = request.files.getlist('gallery')[:10]
            for i, f in enumerate(files):
                if f and f.filename and is_allowed_image(f):
                    try:
                        f.seek(0, 2)
                        f_sz = f.tell()
                        f.seek(0)
                        if f_sz <= 15 * 1024 * 1024:
                            filename = 'vehicle_' + str(vehicle_id) + '_' + str(int(__import__('time').time())) + '_' + str(i) + '_' + secure_filename(f.filename)
                            file_data = f.read()
                            supabase.storage.from_('uploads').upload(path=filename, file=file_data, file_options={"content-type": f.content_type})
                            img_url = supabase.storage.from_('uploads').get_public_url(filename)
                            cur.execute("INSERT INTO vehicle_images (vehicle_id, image_path, order_index) VALUES (%s, %s, %s)", (vehicle_id, img_url, i))
                            if i == 0:
                                vehicle_image = img_url  # Update main image to first new photo
                    except Exception:
                        pass
        # Auto-register location in locations table so it connects to System Settings Branches
        if data.get('location'):
            _ensure_location_exists(cur, data.get('location'))

        cur.execute(
            "UPDATE vehicles SET brand=%s, model=%s, plate_number=%s, vehicle_type=%s, transmission=%s, fuel_type=%s, seats=%s, location=%s, status=COALESCE(%s, status), daily_rate=%s, vehicle_image=%s, color=%s, mileage_type=%s, mileage_km_per_day=%s, year_model=%s, odometer=%s, fuel_level=%s, next_service_schedule=%s, lto_expiry_date=%s, gps_device_token=%s, gps_device_name=%s WHERE id=%s",
            (data.get('brand'), data.get('model'), data.get('plate_number'), data.get('vehicle_type'),
             data.get('transmission'), data.get('fuel_type'), seats, data.get('location'),
             data.get('status'), daily_rate, vehicle_image, color, mileage_type, mileage_km_per_day, year_model,
             odometer, fuel_level, next_service_schedule, lto_expiry_date, gps_device_token, gps_device_name, vehicle_id)
        )
        commit_db()
        return jsonify({"message": "Vehicle updated"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/vehicles/bulk-status', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/vehicles/bulk-status', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/admin/vehicles/bulk-status', methods=['PATCH', 'PUT', 'POST'])
def bulk_update_vehicle_status():
    """Bulk update vehicle status for all, filtered, or custom selected vehicles."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.get_json(silent=True) or request.form or {}
    new_status = str(data.get('status', '') or '').strip()
    if not new_status:
        return jsonify({"error": "Status is required"}), 400

    allowed_veh_statuses = ['Available', 'Booked', 'Rented', 'Maintenance', 'Repair', 'Unavailable', 'Archived']
    if new_status not in allowed_veh_statuses:
        return jsonify({"error": f"Invalid status. Allowed: {', '.join(allowed_veh_statuses)}"}), 400

    target_scope = str(data.get('scope', 'custom') or 'custom').strip().lower()
    vehicle_ids = data.get('vehicle_ids') or []

    try:
        cur = get_cursor()
        updated_count = 0

        if target_scope == 'all':
            cur.execute("UPDATE vehicles SET status = %s WHERE status != 'Archived'", (new_status,))
            updated_count = cur.rowcount
        elif target_scope == 'maintenance':
            cur.execute("UPDATE vehicles SET status = %s WHERE status = 'Maintenance'", (new_status,))
            updated_count = cur.rowcount
        elif target_scope == 'unavailable':
            cur.execute("UPDATE vehicles SET status = %s WHERE status = 'Unavailable'", (new_status,))
            updated_count = cur.rowcount
        elif target_scope == 'available':
            cur.execute("UPDATE vehicles SET status = %s WHERE status = 'Available'", (new_status,))
            updated_count = cur.rowcount
        else:
            # Custom selection by vehicle IDs
            if not isinstance(vehicle_ids, list) or len(vehicle_ids) == 0:
                return jsonify({"error": "Please provide a list of vehicle_ids to update"}), 400
            clean_ids = [int(x) for x in vehicle_ids if str(x).isdigit()]
            if not clean_ids:
                return jsonify({"error": "No valid vehicle IDs provided"}), 400
            cur.execute("UPDATE vehicles SET status = %s WHERE id = ANY(%s)", (new_status, clean_ids))
            updated_count = cur.rowcount

        commit_db()
        return jsonify({
            "message": f"Successfully updated {updated_count} vehicle(s) to {new_status}",
            "updated_count": updated_count,
            "status": new_status
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/vehicles/<int:vehicle_id>/status', methods=['PATCH', 'PUT', 'POST'])
@app.route('/vehicles/<int:vehicle_id>/status/', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/vehicles/<int:vehicle_id>/status', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/vehicles/<int:vehicle_id>/status/', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/status', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/status/', methods=['PATCH', 'PUT', 'POST'])
def update_vehicle_status(vehicle_id):
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.json or request.form or {}
    new_status = str(data.get('status', '') or '').strip()
    if not new_status:
        return jsonify({"error": "Status is required"}), 400
    allowed_veh_statuses = ['Available', 'Booked', 'Rented', 'Maintenance', 'Repair', 'Unavailable', 'Archived']
    if new_status not in allowed_veh_statuses:
        return jsonify({"error": f"Invalid vehicle status. Allowed: {', '.join(allowed_veh_statuses)}"}), 400
    try:
        cur = get_cursor()
        cur.execute("UPDATE vehicles SET status = %s WHERE id = %s", (new_status, vehicle_id))
        commit_db()
        return jsonify({"message": "Status updated successfully", "status": new_status}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/vehicles/<int:vehicle_id>/rate', methods=['PATCH', 'PUT', 'POST'])
@app.route('/vehicles/<int:vehicle_id>/rate/', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/vehicles/<int:vehicle_id>/rate', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/vehicles/<int:vehicle_id>/rate/', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/rate', methods=['PATCH', 'PUT', 'POST'])
@app.route('/api/admin/vehicles/<int:vehicle_id>/rate/', methods=['PATCH', 'PUT', 'POST'])
def update_vehicle_rate(vehicle_id):
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.get_json(silent=True) or request.form or {}
    raw_rate = data.get('daily_rate')
    if raw_rate is None:
        return jsonify({"error": "daily_rate is required"}), 400
    
    try:
        dr_str = str(raw_rate).replace('PHP', '').replace('Php', '').replace('₱', '').replace('/day', '').replace('/DAY', '').replace(',', '').strip()
        daily_rate = float(dr_str)
        if daily_rate < 0 or daily_rate > 1000000:
            return jsonify({"error": "Daily rate must be between 0 and 1,000,000 PHP"}), 400
        
        cur = get_cursor()
        cur.execute("SELECT brand, model, plate_number, daily_rate FROM vehicles WHERE id = %s", (vehicle_id,))
        v_row = cur.fetchone() or {}
        old_rate = float(v_row.get('daily_rate') or 0.0)
        v_title = f"{v_row.get('brand') or ''} {v_row.get('model') or ''} ({v_row.get('plate_number') or f'ID {vehicle_id}'})".strip()

        cur.execute("UPDATE vehicles SET daily_rate = %s WHERE id = %s", (daily_rate, vehicle_id))
        commit_db()

        requester_id = data.get('admin_id') or data.get('requester_id')
        try:
            admin_name = 'Admin'
            if requester_id:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (requester_id,))
                u_row = cur.fetchone()
                if u_row: admin_name = u_row['full_name']
            log_activity(
                admin_id=requester_id or 1,
                admin_name=admin_name,
                action='UPDATE_VEHICLE_RATE',
                target_type='FLEET_CALENDAR',
                target_id=vehicle_id,
                details=f"Updated daily rate of {v_title} from ₱{old_rate:,.2f} to ₱{daily_rate:,.2f}/day on Fleet Calendar"
            )
        except Exception as _log_e:
            print(f"[LOG_ERR] update_vehicle_rate: {_log_e}")

        return jsonify({"message": "Vehicle daily rate updated successfully", "daily_rate": daily_rate}), 200
    except ValueError:
        return jsonify({"error": "Invalid rate value"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()




@app.route('/vehicles/<int:vehicle_id>', methods=['DELETE'])
@app.route('/vehicles/<int:vehicle_id>/', methods=['DELETE'])
@app.route('/api/vehicles/<int:vehicle_id>', methods=['DELETE'])
@app.route('/api/vehicles/<int:vehicle_id>/', methods=['DELETE'])
def delete_vehicle(vehicle_id):
    # Verify admin access
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    try:
        cur = get_cursor()

        # Check vehicle existence and status
        cur.execute("SELECT id, brand, model, plate_number, status FROM vehicles WHERE id = %s", (vehicle_id,))
        veh = cur.fetchone()
        if not veh:
            return jsonify({"error": f"Vehicle #{vehicle_id} not found"}), 404

        status_str = (veh.get('status') or '').strip().lower()
        if status_str != 'archived':
            car_label = f"{veh.get('brand', '')} {veh.get('model', '')} ({veh.get('plate_number', '')})".strip()
            return jsonify({"error": f"Only archived vehicles can be permanently deleted. Please archive '{car_label}' before deleting."}), 400

        # Safety: Check if there are active or ongoing bookings for this vehicle
        cur.execute("""
            SELECT COUNT(*) AS active_cnt
            FROM bookings
            WHERE vehicle_id = %s
              AND LOWER(COALESCE(status, '')) IN ('pending', 'approved', 'confirmed', 'picked up', 'ongoing')
        """, (vehicle_id,))
        act_row = cur.fetchone()
        active_cnt = (act_row.get('active_cnt') or 0) if act_row else 0
        if active_cnt > 0:
            return jsonify({"error": f"Cannot delete vehicle: It has {active_cnt} active or ongoing booking(s). Please complete or cancel them first."}), 400

        # Safely detach completed/cancelled historical bookings so revenue/reports are preserved
        try:
            cur.execute("UPDATE bookings SET vehicle_id = NULL WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        # Detach any assigned drivers or users
        try:
            cur.execute("UPDATE users SET assigned_vehicle_id = NULL WHERE assigned_vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        # Cascade dependent auxiliary records
        try:
            cur.execute("DELETE FROM vehicle_images WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        try:
            cur.execute("DELETE FROM vehicle_expenses WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        try:
            cur.execute("DELETE FROM vehicle_inspections WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        try:
            cur.execute("DELETE FROM reviews WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        try:
            cur.execute("DELETE FROM gps_tracking_logs WHERE vehicle_id = %s", (vehicle_id,))
        except Exception:
            pass

        # Permanently delete the vehicle row
        cur.execute("DELETE FROM vehicles WHERE id = %s", (vehicle_id,))
        commit_db()

        car_name = f"{veh.get('brand', '')} {veh.get('model', '')} ({veh.get('plate_number', '')})".strip()
        try:
            log_activity(
                admin_id=0,
                admin_name='Admin',
                action='PERMANENT_DELETE_VEHICLE',
                target_type='VEHICLE',
                target_id=str(vehicle_id),
                details=f"Permanently purged archived vehicle {car_name} (ID #{vehicle_id}) from database"
            )
        except Exception:
            pass

        return jsonify({"success": True, "message": f"Vehicle {car_name} permanently deleted"}), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

    finally:
        if 'cur' in locals(): cur.close()



@app.route('/vehicles/check-availability', methods=['POST'])
@app.route('/api/vehicles/check-availability', methods=['POST'])
def check_vehicle_availability():
    """
    Check if a vehicle has any conflicting bookings for the requested dates.
    Returns:
      - available: True if no conflict
      - conflict: details of the conflicting booking (nearest one that overlaps)
      - next_available_from: the date after the conflicting booking ends
    """
    try:
        data = request.get_json() or {}
        vehicle_id = data.get('vehicle_id')
        start_date = data.get('start_date')
        end_date = data.get('end_date')

        if not vehicle_id or not start_date or not end_date:
            return jsonify({'error': 'vehicle_id, start_date, and end_date are required'}), 400

        cur = get_cursor()

        # Check vehicle operational status first
        cur.execute("SELECT id, brand, model, status FROM vehicles WHERE id = %s", (vehicle_id,))
        veh_row = cur.fetchone()
        if not veh_row:
            return jsonify({'available': False, 'reason': 'Vehicle not found'}), 404

        veh_status = (veh_row.get('status') or '').strip()
        if veh_status.lower() in ('maintenance', 'repair', 'service', 'sold', 'unavailable', 'inactive', 'disabled'):
            return jsonify({
                'available': False,
                'conflict': {
                    'booking_id': 'Status',
                    'start_date': str(start_date),
                    'end_date': str(end_date),
                    'status': veh_status
                },
                'reason': f"Vehicle is currently {veh_status} and cannot be booked."
            }), 200

        # Check for blackout dates
        cur.execute("""
            SELECT id, reason, affected_vehicles 
            FROM blackout_dates 
            WHERE start_date <= %s AND end_date >= %s
        """, (end_date, start_date))
        blackouts = cur.fetchall()
        for b in blackouts:
            if not b.get('affected_vehicles') or b['affected_vehicles'] == 'all':
                return jsonify({
                    'available': False,
                    'conflict': {
                        'booking_id': 'Blackout',
                        'start_date': str(b['start_date']),
                        'end_date': str(b['end_date']),
                        'status': b['reason']
                    },
                    'next_available_from': str(b['end_date']) # Simplified
                }), 200
            affected = [v.strip() for v in b['affected_vehicles'].split(',')]
            if str(vehicle_id) in affected:
                return jsonify({
                    'available': False,
                    'conflict': {
                        'booking_id': 'Blackout',
                        'start_date': str(b['start_date']),
                        'end_date': str(b['end_date']),
                        'status': b['reason']
                    },
                    'next_available_from': str(b['end_date'])
                }), 200

        # Find any overlapping active bookings with minute precision
        req_st = (data.get('start_time') or '08:00').strip()
        req_et = (data.get('end_time') or '08:00').strip()
        cur.execute("""
            SELECT id, start_date, end_date, start_time, end_time, status,
                   (end_date + INTERVAL '1 day')::date as next_available
            FROM bookings
            WHERE vehicle_id = %s
              AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
              AND start_date <= %s
              AND end_date >= %s
            ORDER BY start_date ASC
        """, (vehicle_id, end_date, start_date))

        candidates = cur.fetchall()
        for cand in candidates:
            if check_booking_collision(
                cand['start_date'], cand.get('start_time'), cand['end_date'], cand.get('end_time'),
                start_date, req_st, end_date, req_et
            ):
                c = dict(cand)
                return jsonify({
                    'available': False,
                    'conflict': {
                        'booking_id': c['id'],
                        'start_date': str(c['start_date']),
                        'start_time': c.get('start_time'),
                        'end_date': str(c['end_date']),
                        'end_time': c.get('end_time'),
                        'status': c['status']
                    },
                    'next_available_from': str(c['next_available'])
                }), 200

        # Also check if the requested end_date is close to a future booking
        # so we can warn the user about extending limits
        cur.execute("""
            SELECT id, start_date, end_date, status
            FROM bookings
            WHERE vehicle_id = %s
              AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
              AND start_date > %s
            ORDER BY start_date ASC
            LIMIT 1
        """, (vehicle_id, end_date))

        upcoming = cur.fetchone()
        upcoming_info = None
        if upcoming:
            u = dict(upcoming)
            upcoming_info = {
                'start_date': str(u['start_date']),
                'end_date': str(u['end_date']),
                'status': u['status']
            }

        return jsonify({
            'available': True,
            'next_booking': upcoming_info
        }), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/vehicles/categories', methods=['GET'], strict_slashes=False)
@app.route('/api/vehicles/categories', methods=['GET'])
def get_vehicle_categories():

    try:

        cur = get_cursor()

        cur.execute("""

            SELECT 

                MIN(id) as id,

                brand,

                model,

                -- Use image from first AVAILABLE unit (not in permanent out-of-service states)
                -- Falls back to any unit image if none are available
                COALESCE(
                    MIN(CASE WHEN LOWER(status) NOT IN ('maintenance','repair','service','sold','unavailable','inactive','disabled') THEN vehicle_image END),
                    MIN(vehicle_image)
                ) as vehicle_image,
                MIN(daily_rate) as daily_rate,
                MIN(vehicle_type) as vehicle_type,
                MIN(seats) as seats,
                MIN(fuel_type) as fuel_type,
                MIN(transmission) as transmission,
                MIN(location) as location,
                COUNT(*) as total_units,
                -- Count units that are operationally available (not permanently out of service).
                -- 'Rented' is intentionally included because a car booked for June 25-26 is
                -- still bookable for other dates — overlap is enforced at booking time, not here.
                SUM(CASE WHEN LOWER(status) NOT IN ('maintenance','repair','service','sold','unavailable','inactive','disabled') THEN 1 ELSE 0 END) as available_units
            FROM vehicles
            WHERE LOWER(status) != 'sold'
            GROUP BY brand, model
            ORDER BY brand, model
        """)

        categories = cur.fetchall()

        result = []

        for c in categories:

            d = dict(c)

            # Convert Decimal to float for JSON serialization

            if d.get('daily_rate'):

                d['daily_rate'] = float(d['daily_rate'])

            d['available_units'] = int(d.get('available_units') or 0)

            d['total_units'] = int(d.get('total_units') or 0)

            result.append(d)

        return jsonify(result), 200

    except Exception as e:

        import traceback

        print(f"ERROR in get_vehicle_categories: {traceback.format_exc()}")

        return jsonify({"error": str(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/vehicles/<int:vehicle_id>', methods=['GET'])
@app.route('/vehicles/<int:vehicle_id>/', methods=['GET'])
@app.route('/api/vehicles/<int:vehicle_id>', methods=['GET'])
@app.route('/api/vehicles/<int:vehicle_id>/', methods=['GET'])
def get_vehicle_details_v2(vehicle_id):


    user_id = request.args.get('user_id')
    if user_id:
        try:
            user_id = int(user_id)
        except (ValueError, TypeError):
            user_id = None

    try:

        cur = get_cursor()

        cur.execute("SELECT * FROM vehicles WHERE id = %s", (vehicle_id,))

        vehicle = cur.fetchone()

        if not vehicle:

            return jsonify({"error": "Vehicle not found"}), 404

        v_dict = dict(vehicle)



        # Reviews

        cur.execute("""

            SELECT r.*, u.full_name, u.profile_picture 

            FROM reviews r

            JOIN users u ON r.user_id = u.id

            WHERE r.vehicle_id = %s

            ORDER BY r.created_at DESC

        """, (vehicle_id,))

        v_dict['reviews'] = [dict(r) for r in cur.fetchall()]



        # Avg Rating

        cur.execute("SELECT AVG(rating) as avg_rating FROM reviews WHERE vehicle_id = %s", (vehicle_id,))

        avg_row = cur.fetchone()

        avg = avg_row['avg_rating'] if avg_row else None

        v_dict['avg_rating'] = float(avg) if avg else 0



        # Favorite status

        v_dict['is_favorite'] = False

        if user_id and user_id != 'null':

            cur.execute("SELECT 1 FROM favorites WHERE user_id = %s AND vehicle_id = %s", (user_id, vehicle_id))

            if cur.fetchone():

                v_dict['is_favorite'] = True



        # Gallery Images

        try:

            cur.execute("SELECT id, image_path, is_primary, order_index FROM vehicle_images WHERE vehicle_id = %s ORDER BY order_index ASC, id ASC", (vehicle_id,))

            gallery_images = cur.fetchall()

        except Exception:

            cur.execute("SELECT id, image_path, is_primary, id as order_index FROM vehicle_images WHERE vehicle_id = %s ORDER BY id ASC", (vehicle_id,))

            gallery_images = cur.fetchall()



        v_dict['gallery'] = [row['image_path'] for row in gallery_images]

        v_dict['gallery_details'] = [dict(row) for row in gallery_images]



        # Pickup Instructions

        try:

            cur.execute("SELECT description FROM pickup_instructions")

            instructions = cur.fetchall()

            v_dict['pickup_instructions'] = [row['description'] for row in instructions]

        except Exception:

            v_dict['pickup_instructions'] = []



        return jsonify(v_dict), 200

    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/stats', methods=['GET'], strict_slashes=False)
@app.route('/api/admin/stats', methods=['GET'])
def get_admin_stats_v2():
    admin_id = request.args.get('admin_id')
    try:
        cur = get_cursor()
        location_filter = None
        if admin_id and str(admin_id).strip().isdigit():
            cur.execute("SELECT role, assigned_location FROM users WHERE id=%s", (int(admin_id),))
            adm = cur.fetchone()
            location_filter = adm['assigned_location'] if adm and adm['role'] == 'admin' else None

        period = request.args.get('period', 'today')
        date_from = request.args.get('date_from', '')
        date_to = request.args.get('date_to', '')

        stats = {"total_revenue": 0, "total_bookings": 0, "active_vehicles": 0}

        # Date filter SQL based on period
        date_filter = ""
        params = []
        if period == 'today':
            date_filter = " AND b.start_date::date = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Manila')::date"
        elif period == 'thismonth':
            date_filter = " AND DATE_TRUNC('month', b.start_date::date) = DATE_TRUNC('month', (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Manila')::date)"
        elif period == 'thisyear':
            date_filter = " AND DATE_TRUNC('year', b.start_date::date) = DATE_TRUNC('year', (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Manila')::date)"
        elif period == 'custom':
            if date_from:
                date_filter += " AND b.start_date::date >= %s::date"
                params.append(date_from)
            if date_to:
                date_filter += " AND b.start_date::date <= %s::date"
                params.append(date_to)

        rev_q = "SELECT SUM(total_price) as rev FROM bookings b WHERE b.payment_status IN ('Paid', 'Fully Paid')" + date_filter
        book_q = "SELECT COUNT(*) as count FROM bookings b WHERE 1=1" + date_filter
        v_q = "SELECT COUNT(*) as count FROM vehicles WHERE status = 'Available'"
        refund_q = "SELECT COALESCE(SUM(refund_amount), 0) as refund_total FROM bookings b WHERE payment_status = 'Refunded'" + date_filter

        if location_filter:
            cur.execute(rev_q + " AND b.pickup_location = %s", tuple(params + [location_filter]))
            stats['total_revenue'] = float(cur.fetchone()['rev'] or 0)

            cur.execute(book_q + " AND b.pickup_location = %s", tuple(params + [location_filter]))
            stats['total_bookings'] = int(cur.fetchone()['count'] or 0)

            cur.execute(v_q + " AND location = %s", (location_filter,))
            stats['active_vehicles'] = int(cur.fetchone()['count'] or 0)

            cur.execute(refund_q + " AND b.pickup_location = %s", tuple(params + [location_filter]))
            stats['total_refunds'] = float(cur.fetchone()['refund_total'] or 0)
        else:
            cur.execute(rev_q, tuple(params))
            stats['total_revenue'] = float(cur.fetchone()['rev'] or 0)

            cur.execute(book_q, tuple(params))
            stats['total_bookings'] = int(cur.fetchone()['count'] or 0)

            cur.execute(v_q)
            stats['active_vehicles'] = int(cur.fetchone()['count'] or 0)

            cur.execute(refund_q, tuple(params))
            stats['total_refunds'] = float(cur.fetchone()['refund_total'] or 0)

        # 1. Filtered Revenue Trend (matches the active dashboard filter)
        loc_clause = " AND b.pickup_location = %s" if location_filter else ""
        trend_params = list(params)
        if location_filter:
            trend_params.append(location_filter)

        if period == 'thisyear':
            # Group by month for yearly view
            trend_q = f"""
                SELECT TO_CHAR(b.start_date, 'Mon') as day, EXTRACT(MONTH FROM b.start_date) as m_num,
                       SUM(CASE WHEN b.payment_status IN ('Paid', 'Fully Paid') THEN b.total_price ELSE 0 END) as amount
                FROM bookings b
                WHERE 1=1 {date_filter} {loc_clause}
                GROUP BY day, m_num
                ORDER BY m_num ASC
            """
        elif period == 'today':
            # start_date is a DATE column — can't extract hours; group by date instead
            trend_q = f"""
                SELECT TO_CHAR(b.start_date, 'Mon DD') as day,
                       EXTRACT(DOY FROM b.start_date) as hr,
                       SUM(CASE WHEN b.payment_status IN ('Paid', 'Fully Paid') THEN b.total_price ELSE 0 END) as amount
                FROM bookings b
                WHERE 1=1 {date_filter} {loc_clause}
                GROUP BY day, hr
                ORDER BY hr ASC
            """
        else:
            # Group by day for this month or custom date range
            trend_q = f"""
                SELECT TO_CHAR(b.start_date, 'YYYY-MM-DD') as day,
                       SUM(CASE WHEN b.payment_status IN ('Paid', 'Fully Paid') THEN b.total_price ELSE 0 END) as amount
                FROM bookings b
                WHERE 1=1 {date_filter} {loc_clause}
                GROUP BY day
                ORDER BY day ASC
            """
        cur.execute(trend_q, tuple(trend_params))
        trend = [{"day": str(t['day']), "amount": float(t['amount'] or 0)} for t in cur.fetchall()]

        # Fleet distribution
        if location_filter:
            cur.execute("SELECT status, COUNT(*) as count FROM vehicles WHERE location = %s GROUP BY status", (location_filter,))
        else:
            cur.execute("SELECT status, COUNT(*) as count FROM vehicles GROUP BY status")
        fleet = [{"status": f['status'], "count": int(f['count'])} for f in cur.fetchall()]

        # 2. Filtered Booking status breakdown (matches the active dashboard filter)
        status_params = list(params)
        if location_filter:
            status_params.append(location_filter)
        status_q = f"SELECT b.status, COUNT(*) as count FROM bookings b WHERE 1=1 {date_filter} {loc_clause} GROUP BY b.status ORDER BY count DESC"
        cur.execute(status_q, tuple(status_params))
        booking_breakdown = {r['status'].lower(): int(r['count']) for r in cur.fetchall()}

        user_stats = {
            "email": {"verified": 0, "unverified": 0},
            "license": {"approved": 0, "pending": 0, "rejected": 0}
        }

        # 3. Filtered Top Performing Vehicles (matches active dashboard filter)
        try:
            top_params = list(params)
            veh_loc_clause = ""
            if location_filter:
                veh_loc_clause = " AND v.location = %s"
                top_params.append(location_filter)

            top_q = f"""
                SELECT v.brand, v.model, v.plate_number,
                       COUNT(b.id) as booking_count,
                       COALESCE(SUM(CASE WHEN b.payment_status IN ('Paid', 'Fully Paid') THEN b.total_price ELSE 0 END), 0) as revenue
                FROM vehicles v
                JOIN bookings b ON b.vehicle_id = v.id
                WHERE 1=1 {date_filter} {veh_loc_clause}
                GROUP BY v.id, v.brand, v.model, v.plate_number
                ORDER BY revenue DESC, booking_count DESC
                LIMIT 5
            """
            cur.execute(top_q, tuple(top_params))
            top_vehicles = [{"brand": r.get('brand'), "model": r.get('model'), "plate_number": r.get('plate_number'), "booking_count": int(r.get('booking_count') or 0), "revenue": float(r.get('revenue') or 0)} for r in cur.fetchall()]
        except Exception as e:
            print("ERROR in topVehicles query:", e)
            top_vehicles = []

        return jsonify({
            "summary": stats, 
            "total_revenue": stats['total_revenue'], 
            "total_bookings": stats['total_bookings'],
            "total_refunds": stats.get('total_refunds', 0),
            "revenueTrend": trend, 
            "fleetDistribution": fleet,
            "bookingsByStatus": booking_breakdown,
            "userStats": user_stats,
            "topVehicles": top_vehicles
        }), 200

    except Exception as e: 
        print(f"ERROR in get_admin_stats: {e}")
        return jsonify({"error": str(e)}), 500

    finally:
        if 'cur' in locals(): cur.close()



@app.route('/admin/dashboard-stats', methods=['GET'])
@app.route('/api/admin/dashboard-stats', methods=['GET'])
def get_admin_detailed_stats():

    admin_id = request.args.get('admin_id')

    try:

        cur = get_cursor()

        cur.execute("SELECT role, assigned_location FROM users WHERE id=%s", (admin_id,))

        admin = cur.fetchone()

        

        if not admin or admin['role'] not in ['admin', 'super_admin']:

            return jsonify({"error": "Forbidden"}), 403



        location_filter = admin['assigned_location'] if admin['role'] == 'admin' else None



        bk_query = "SELECT COUNT(*) as count FROM bookings b"

        vh_query = "SELECT COUNT(*) as count FROM vehicles v"

        params = []



        if location_filter:

            bk_query += " WHERE b.pickup_location = %s"

            vh_query += " WHERE v.location = %s"

            params.append(location_filter)



        cur.execute(bk_query, tuple(params))

        total_bookings = cur.fetchone()['count']

        

        cur.execute(vh_query, tuple(params))

        total_vehicles = cur.fetchone()['count']



        stats = {

            "total_bookings": total_bookings,

            "total_vehicles": total_vehicles,

            "role": admin['role']

        }



        rev_query = "SELECT SUM(total_price) as revenue FROM bookings b"

        if location_filter:

            rev_query += " WHERE b.pickup_location = %s AND b.status = 'Confirmed'"

        else:

            rev_query += " WHERE b.status = 'Confirmed'"

            

        cur.execute(rev_query, tuple(params))

        revenue = cur.fetchone()['revenue'] or 0

        stats["total_revenue"] = float(revenue)



        return jsonify(stats), 200

    except Exception as e:

        return jsonify({"error": str(e)}), 400

    finally:

        if 'cur' in locals(): cur.close()



@app.route('/admin/change-password', methods=['POST'])
@app.route('/api/admin/change-password', methods=['POST'])
def change_admin_password():

    data = request.json

    user_id = data.get('user_id')

    new_password = data.get('new_password')



    if not user_id or not new_password:

        return jsonify({"error": "Missing user_id or password"}), 400

    if len(str(new_password)) < 6 or len(str(new_password)) > 64:
        return jsonify({"error": "Password must be between 6 and 64 characters"}), 400



    try:

        cur = get_cursor()

        cur.execute("SELECT id, role FROM users WHERE id=%s", (user_id,))

        user = cur.fetchone()

        if not user or user['role'] not in ['admin', 'super_admin']:

            return jsonify({"error": "Unauthorized"}), 403



        hashed_pw = bcrypt.hashpw(new_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        cur.execute("UPDATE users SET password=%s WHERE id=%s", (hashed_pw, user_id))
        commit_db()
        return jsonify({"message": "Password updated successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()

        

@app.route('/admin/settings', methods=['GET', 'POST'])
@app.route('/api/admin/settings', methods=['GET', 'POST'])
def handle_admin_settings():

    """Unified endpoint for viewing and updating system settings."""

    if request.method == 'GET':

        try:

            cur = get_cursor()

            cur.execute("SELECT key, value, description FROM settings WHERE key NOT LIKE 'qrph_img_%' ORDER BY key ASC")

            settings = cur.fetchall()

            return jsonify([dict(s) for s in settings]), 200

        except Exception as e:

            return jsonify({"error": str(e)}), 400

        finally:

            if 'cur' in locals(): cur.close()

    

    elif request.method == 'POST':
        is_authorized, err_resp = verify_admin_access()
        if not is_authorized:
            return err_resp

        data = request.json or {}
        requester_id = (
            data.get('requester_id') or data.get('admin_id') or
            request.args.get('requester_id') or request.args.get('admin_id') or
            request.headers.get('X-Admin-Id')
        )
        updates = data.get('settings', [])

        if not updates:
            return jsonify({"error": "Missing settings payload"}), 400

        if not isinstance(updates, list):
            return jsonify({"error": "Settings payload must be a list"}), 400
        if len(updates) > 100:
            return jsonify({"error": "Settings batch exceeds maximum limit (100)"}), 400

        try:
            cur = get_cursor()
            user = None
            if requester_id:
                cur.execute("SELECT id, full_name, role FROM users WHERE id=%s", (requester_id,))
                user = cur.fetchone()

            if not user:
                # If bearer token or admin secret was used, find any active admin for the audit log
                cur.execute("SELECT id, full_name, role FROM users WHERE role ILIKE '%admin%' ORDER BY id ASC LIMIT 1")
                user = cur.fetchone() or {'id': 0, 'full_name': 'Super Admin'}
                requester_id = user['id']

            SETTINGS_NUMERIC_CONFIG = {
                'long_term_discount_percent':        (0, 100, int),
                'loyalty_max_discount_percent':      (0, 100, int),
                'cancellation_penalty_percent':      (0, 100, int),
                'cancellation_deadline_hours':       (1, 168, int),
                'loyalty_points_spend_ratio':        (1, 9999, int),
                'loyalty_points_value':              (0.01, 100.0, float),
                'mileage_limit':                     (10, 9999, int),
                'refuel_full_tank_price':            (500, 10000, int),
                'long_term_discount_days':           (1, 365, int),
                'extension_conflict_deadline_hours': (1, 720, int),
                'max_booking_duration_days':         (1, 3650, int),
                'violation_max_strikes':             (1, 10, int),
                'violation_1st_suspension_hours':    (1, 168, int),
                'violation_2nd_suspension_days':     (1, 60, int),
                'violation_commitment_fee_amount':   (0, 5000, int),
                'violation_auto_reset_clean_days':   (1, 365, int),
                'late_return_grace_period_mins':     (0, 1440, int),
                'late_return_hourly_rate':           (0, 10000, int),
                'late_return_fixed_base_fee':        (0, 10000, int),
                'late_return_max_penalty_cap':       (0, 50000, int),
                'cleaning_fee_standard':             (0, 10000, int),
                'refuel_price_per_liter':            (1, 300, int),
                'regular_customer_min_bookings':     (1, 100, int),
                'payment_fee_card_percent':          (0, 50.0, float),
                'payment_fee_ewallet_percent':       (0, 50.0, float),
                'payment_fee_cash_percent':          (0, 50.0, float),
                'driver_daily_wage':                 (100, 10000, int),
                'driver_shift_hours':                (1, 24, int),
                'driver_overtime_rate':              (0, 1000, int),
            }
            BOOLEAN_SETTINGS = {
                'require_license_verification', 'require_emergency_contact', 'require_live_selfie',
                'ai_assistant_enabled', 'ai_assistant_autoreply_enabled', 'chat_faq_enabled',
                'chat_faq_autoreply_enabled', 'enable_newsletter', 'violation_warning_15min_enabled',
                'violation_warning_5min_enabled', 'late_return_auto_apply_enabled',
                'block_booking_on_unpaid_penalty', 'regular_customer_auto_qualify',
                'regular_customer_downpayment_exempt', 'driver_service_enabled'
            }

            for item in updates:
                k = item.get('key')
                v = item.get('value', '')
                if not k:
                    continue
                if k in SETTINGS_NUMERIC_CONFIG:
                    min_val, max_val, cast_type = SETTINGS_NUMERIC_CONFIG[k]
                    try:
                        num_v = cast_type(float(v))
                        if num_v < min_val:
                            num_v = min_val
                        elif num_v > max_val:
                            num_v = max_val
                        v = str(num_v)
                    except (ValueError, TypeError):
                        continue
                elif k in BOOLEAN_SETTINGS:
                    v = 'true' if str(v).lower() in ['true', '1', 'yes'] else 'false'
                else:
                    v = str(v)[:5000] if k in ['rental_terms', 'ai_assistant_greeting', 'ai_assistant_fallback', 'driver_meals_lodging_policy'] else str(v)[:255]

                cur.execute("UPDATE settings SET value=%s, updated_at=CURRENT_TIMESTAMP WHERE key=%s", (v, k))
            
            commit_db()

            log_activity(
                admin_id=requester_id,
                admin_name=user['full_name'],
                action='UPDATE_SYSTEM_SETTINGS',
                target_type='SYSTEM',
                details=f"Updated {len(updates)} system settings."
            )

            return jsonify({"message": "Settings updated successfully"}), 200

        except Exception as e:

            return jsonify({"error": str(e)}), 400

        finally:

            if 'cur' in locals(): cur.close()



@app.route('/locations', methods=['GET'])
@app.route('/public/locations', methods=['GET'])
@app.route('/api/locations', methods=['GET'])
@app.route('/api/public/locations', methods=['GET'])
def get_locations():
    try:
        cur = get_cursor()
        cur.execute("SELECT location_id, location_id AS id, name, province, municipality, barangay, delivery_fee FROM locations WHERE LOWER(name) NOT LIKE '%other%' ORDER BY name ASC")
        rows = cur.fetchall()
        return jsonify([dict(r) for r in rows]), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/locations', methods=['POST'])
@app.route('/api/admin/locations', methods=['POST'])
def add_location():
    try:
        data = request.json or {}
        requester_id = data.get('requester_id')
        name = (data.get('name') or '').strip()[:60]
        province = (data.get('province', '') or '').strip()[:40]
        municipality = (data.get('municipality', '') or '').strip()[:40]
        barangay = (data.get('barangay', '') or '').strip()[:40]
        try:
            delivery_fee = max(0.0, float(data.get('delivery_fee', 0.00) or 0.00))
            if delivery_fee > 10000: delivery_fee = 10000.0
        except (ValueError, TypeError):
            delivery_fee = 0.00

        if not requester_id or not name:
            return jsonify({"error": "Missing requester_id or name"}), 400

        cur = get_cursor()
        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))
        user = cur.fetchone()
        role = (user.get('role') or '').lower().replace(' ', '_') if user else ''
        if not user or role not in ('admin', 'super_admin', 'superadmin', 'staff'):
            return jsonify({"error": "Unauthorized. Admin or Staff only."}), 403

        cur.execute("""
            INSERT INTO locations (name, province, municipality, barangay, delivery_fee)
            VALUES (%s, %s, %s, %s, %s) RETURNING location_id, id
        """, (name, province, municipality, barangay, delivery_fee))
        loc_row = cur.fetchone()
        new_id = loc_row.get('location_id') or loc_row.get('id')
        if not loc_row.get('id') and new_id:
            try:
                cur.execute("UPDATE locations SET id = %s WHERE location_id = %s", (new_id, new_id))
            except Exception:
                pass
        commit_db()

        log_activity(
            admin_id=requester_id,
            admin_name=user['full_name'],
            action='ADD_LOCATION',
            target_type='LOCATION',
            target_id=str(new_id),
            details=f"Added location: {name} with fee ₱{delivery_fee}"
        )
        return jsonify({"message": "Location added successfully", "id": new_id}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/locations/<int:loc_id>', methods=['GET', 'PUT', 'DELETE'])
@app.route('/api/admin/locations/<int:loc_id>', methods=['GET', 'PUT', 'DELETE'])
def handle_location_detail(loc_id):
    try:
        cur = get_cursor()

        if request.method == 'GET':
            cur.execute("SELECT id, name, province, municipality, barangay, delivery_fee FROM locations WHERE id=%s", (loc_id,))
            loc = cur.fetchone()
            if not loc:
                return jsonify({"error": "Location not found"}), 404
            return jsonify(dict(loc)), 200

        data = request.json or {}
        requester_id = data.get('requester_id') or request.args.get('requester_id')

        if not requester_id:
            return jsonify({"error": "Missing requester_id"}), 400

        cur.execute("SELECT full_name, role FROM users WHERE id=%s", (requester_id,))
        user = cur.fetchone()
        role = (user.get('role') or '').lower().replace(' ', '_') if user else ''
        if not user or role not in ('admin', 'super_admin', 'superadmin', 'staff'):
            return jsonify({"error": "Unauthorized. Admin or Super Admin only."}), 403

        if request.method == 'PUT':

            name = (data.get('name') or '').strip()[:60]
            province = (data.get('province', '') or '').strip()[:40]
            municipality = (data.get('municipality', '') or '').strip()[:40]
            barangay = (data.get('barangay', '') or '').strip()[:40]
            try:
                delivery_fee = max(0.0, float(data.get('delivery_fee', 0.00) or 0.00))
                if delivery_fee > 10000: delivery_fee = 10000.0
            except (ValueError, TypeError):
                delivery_fee = 0.00

            if not name:
                return jsonify({"error": "Missing location name"}), 400

            # Fetch old name before update to cascade rename to assigned vehicles
            cur.execute("SELECT name FROM locations WHERE id=%s OR location_id=%s", (loc_id, loc_id))
            old_loc_row = cur.fetchone()
            old_name = (old_loc_row.get('name') if isinstance(old_loc_row, dict) else old_loc_row[0]) if old_loc_row else None

            cur.execute("""
                UPDATE locations
                SET name=%s, province=%s, municipality=%s, barangay=%s, delivery_fee=%s
                WHERE id=%s OR location_id=%s
            """, (name, province, municipality, barangay, delivery_fee, loc_id, loc_id))

            # Cascade renamed branch to vehicles
            if old_name and str(old_name).strip() and str(old_name).strip().lower() != name.strip().lower():
                try:
                    cur.execute("""
                        UPDATE vehicles
                        SET location = %s
                        WHERE LOWER(TRIM(location)) = LOWER(TRIM(%s))
                    """, (name, str(old_name).strip()))
                except Exception as ve:
                    print(f"Warning cascading location rename to vehicles: {ve}")

            commit_db()

            log_activity(
                admin_id=requester_id,
                admin_name=user['full_name'],
                action='UPDATE_LOCATION',
                target_type='LOCATION',
                target_id=str(loc_id),
                details=f"Updated location: {name} (Fee: ₱{delivery_fee})"
            )
            return jsonify({"message": "Location updated successfully"}), 200

        elif request.method == 'DELETE':
            cur.execute("SELECT name FROM locations WHERE id=%s OR location_id=%s", (loc_id, loc_id))
            loc_row = cur.fetchone()
            if not loc_row:
                return jsonify({"error": "Location not found"}), 404

            cur.execute("DELETE FROM locations WHERE id=%s OR location_id=%s", (loc_id, loc_id))
            commit_db()

            log_activity(
                admin_id=requester_id,
                admin_name=user['full_name'],
                action='DELETE_LOCATION',
                target_type='LOCATION',
                target_id=str(loc_id),
                details=f"Deleted location: {loc_row['name']}"
            )
            return jsonify({"message": "Location deleted successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/activity-logs', methods=['GET'])
@app.route('/api/admin/activity-logs', methods=['GET'])
def get_activity_logs():
    try:
        cur = get_cursor()
        try:
            page = max(1, int(request.args.get('page', 1) or 1))
        except (ValueError, TypeError):
            page = 1
        try:
            limit = max(1, min(100, int(request.args.get('limit', 50) or 50)))
        except (ValueError, TypeError):
            limit = 50
        filter_type = (request.args.get('filter') or request.args.get('action') or '').strip().lower()[:50]
        search_query = (request.args.get('q') or request.args.get('search') or '').strip().lower()[:50]

        where_clauses = []
        params = []

        if filter_type and filter_type != 'all':
            where_clauses.append("LOWER(action) LIKE %s")
            params.append(f"%{filter_type}%")

        if search_query:
            where_clauses.append("(LOWER(admin_name) LIKE %s OR LOWER(action) LIKE %s OR LOWER(COALESCE(details, '')) LIKE %s)")
            params.extend([f"%{search_query}%", f"%{search_query}%", f"%{search_query}%"])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        if page:
            try:
                page = max(1, int(page))
            except (ValueError, TypeError):
                page = 1
            try:
                limit = max(1, min(100, int(limit))) if limit else 50
            except (ValueError, TypeError):
                limit = 50
            offset = (page - 1) * limit

            # Get total count
            cur.execute(f"SELECT COUNT(*) as total FROM activity_logs {where_sql}", tuple(params))
            total = cur.fetchone()['total']

            # Get paginated logs
            cur.execute(f"SELECT * FROM activity_logs {where_sql} ORDER BY created_at DESC LIMIT %s OFFSET %s", tuple(params + [limit, offset]))
            logs = cur.fetchall()

            return jsonify({
                "logs": logs,
                "total": total,
                "page": page,
                "limit": limit,
                "pages": max(1, (total + limit - 1) // limit)
            }), 200
        else:
            cur.execute(f"SELECT * FROM activity_logs {where_sql} ORDER BY created_at DESC LIMIT 100", tuple(params))
            logs = cur.fetchall()
            return jsonify(logs), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/public/settings', methods=['GET'])
@app.route('/api/public/settings', methods=['GET'])
@app.route('/public-settings', methods=['GET'])
@app.route('/api/public-settings', methods=['GET'])
def get_public_settings():

    """Returns non-sensitive system settings for the customer app."""

    try:

        cur = get_cursor()

        public_keys = [
            'mileage_limit', 
            'long_term_discount_days', 
            'long_term_discount_percent',
            'currency',
            'rental_terms',
            'loyalty_points_spend_ratio',
            'loyalty_points_value',
            'loyalty_max_discount_percent',
            'cancellation_deadline_hours',
            'cancellation_penalty_percent',
            'low_fuel_alert_threshold',
            'require_license_verification',
            'require_emergency_contact',
            'require_live_selfie',
            'extension_conflict_deadline_hours',
            'max_booking_duration_days',
            'enable_newsletter',
            'regular_customer_min_bookings',
            'regular_customer_auto_qualify',
            'regular_customer_downpayment_exempt',
            'payment_fee_card_percent',
            'payment_fee_card_label',
            'driver_service_enabled',
            'driver_daily_wage',
            'driver_shift_hours',
            'driver_overtime_rate',
            'driver_meals_lodging_policy',
        ]

        cur.execute("SELECT key, value FROM settings WHERE key = ANY(%s)", (public_keys,))

        settings = cur.fetchall()

        return jsonify({s['key']: s['value'] for s in settings}), 200

    except Exception as e:

        return jsonify({"error": str(e)}), 400

    finally:

        if 'cur' in locals(): cur.close()





# ==================== CUSTOMER GPS ENDPOINT ====================



@app.route('/vehicles/<int:vehicle_id>/location', methods=['GET'])
@app.route('/api/vehicles/<int:vehicle_id>/location', methods=['GET'])
def get_vehicle_location_for_customer(vehicle_id):

    """

    Customer-facing GPS endpoint.

    Returns latitude, longitude, and last_gps_update for a specific vehicle.

    Only accessible if the requesting user has an active booking for this vehicle.

    """

    user_id = request.args.get('user_id')

    if not user_id:

        return jsonify({"error": "user_id is required"}), 400

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid user_id"}), 400

    try:

        cur = get_cursor()



        # Security: verify the user has an active booking for this vehicle

        cur.execute("""

            SELECT id FROM bookings

            WHERE vehicle_id = %s

              AND user_id = %s

              AND status IN ('Confirmed', 'Approved', 'Picked Up')

            LIMIT 1

        """, (vehicle_id, user_id))

        booking = cur.fetchone()



        if not booking:

            return jsonify({

                "error": "Access denied. No active booking found for this vehicle."

            }), 403



        # Fetch GPS data

        cur.execute(

            "SELECT latitude, longitude, last_gps_update FROM vehicles WHERE id = %s",

            (vehicle_id,)

        )

        vehicle = cur.fetchone()



        if not vehicle:

            return jsonify({"error": "Vehicle not found"}), 404



        return jsonify({

            "vehicle_id": vehicle_id,

            "latitude": vehicle['latitude'],

            "longitude": vehicle['longitude'],

            "last_gps_update": str(vehicle['last_gps_update']) if vehicle['last_gps_update'] else None

        }), 200



    except Exception as e:
        print(f"ERROR in login: {e}")
        return jsonify({"error": sanitize_db_error(e)}), 500

    finally:

        if 'cur' in locals():

            cur.close()





if __name__ == '__main__':
    app.run(host='0.0.0.0', port=9999, debug=True)

    app.run(host='0.0.0.0', port=9999, debug=True)



# ==================== COLOR SELECTION AND VEHICLE UNITS ====================

@app.route('/vehicles/colors', methods=['GET'])
@app.route('/api/vehicles/colors', methods=['GET'])
def get_vehicle_colors():
    """Get available colors for a brand+model."""
    brand = request.args.get('brand', '')
    model = request.args.get('model', '')
    if not brand or not model:
        return jsonify({'error': 'brand and model are required'}), 400
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS color VARCHAR(50) DEFAULT NULL")
        commit_db()
        cur.execute(
            "SELECT DISTINCT COALESCE(color, 'Not Specified') as color, COUNT(*) as total, "
            "SUM(CASE WHEN LOWER(status) NOT IN ('maintenance','repair','service','sold','unavailable','inactive','disabled') THEN 1 ELSE 0 END) as available "
            "FROM vehicles WHERE brand = %s AND model = %s GROUP BY color ORDER BY color",
            (brand, model)
        )
        colors = cur.fetchall()
        return jsonify([dict(c) for c in colors]), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/vehicles/units', methods=['GET'])
@app.route('/api/vehicles/units', methods=['GET'])
def get_vehicle_units():
    """Get all individual units for a brand+model, optionally filtered by color. Only shows available units."""
    brand = str(request.args.get('brand', '')).strip()[:50]
    model = str(request.args.get('model', '')).strip()[:50]
    color = str(request.args.get('color', '')).strip()[:50]
    user_id = request.args.get('user_id', '')
    if user_id:
        try:
            user_id = int(user_id)
        except (ValueError, TypeError):
            user_id = None
    if not brand or not model:
        return jsonify({'error': 'brand and model are required'}), 400

    try:
        cur = get_cursor()
        # Exclude permanently unavailable statuses only.
        # 'Rented' and 'Booked' are intentionally NOT excluded here — a vehicle rented for
        # June 25-26 is still bookable for other dates; overlap is enforced at submit time.
        unavailable = ['maintenance', 'repair', 'service', 'sold', 'unavailable', 'inactive', 'disabled']
        placeholders = ','.join(['%s'] * len(unavailable))

        if color and color != 'all' and color != 'Not Specified':
            cur.execute(
                f"SELECT * FROM vehicles WHERE brand = %s AND model = %s AND COALESCE(color, 'Not Specified') = %s AND LOWER(status) NOT IN ({placeholders}) ORDER BY id ASC",
                [brand, model, color] + unavailable
            )
        else:
            cur.execute(
                f"SELECT * FROM vehicles WHERE brand = %s AND model = %s AND LOWER(status) NOT IN ({placeholders}) ORDER BY id ASC",
                [brand, model] + unavailable
            )
        units = cur.fetchall()
        result = []
        for u in units:
            d = dict(u)
            if d.get('daily_rate'):
                d['daily_rate'] = float(d['daily_rate'])
            d['color_display'] = d.get('color') or 'Not Specified'
            d['is_favorite'] = False
            if user_id:
                cur.execute("SELECT 1 FROM favorites WHERE user_id = %s AND vehicle_id = %s", (user_id, d['id']))
                if cur.fetchone():
                    d['is_favorite'] = True
            try:
                cur.execute("SELECT image_path FROM vehicle_images WHERE vehicle_id = %s ORDER BY order_index ASC, id ASC", (d['id'],))
                d['gallery'] = [g['image_path'] for g in cur.fetchall()]
            except Exception:
                d['gallery'] = []
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/profile-full', methods=['GET'])
@app.route('/api/user/profile-full', methods=['GET'])
def get_full_profile():
    """Get complete user profile including phone, email, license image and license details."""
    user_id = request.args.get('user_id')
    if not user_id:
        return jsonify({'error': 'user_id is required'}), 400
    try:
        user_id_int = int(user_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'user_id must be a valid integer'}), 400
    try:
        cur = get_cursor()
        cur.execute(
            """SELECT user_id, user_id AS id, full_name, email, phone, profile_picture, license_image_url,
                      is_verified, loyalty_points, password,
                      license_number, license_expiry, license_type,
                      COALESCE(is_regular_customer, false) AS is_regular_customer,
                      COALESCE(regular_customer_manual, false) AS regular_customer_manual,
                      (SELECT COUNT(*) FROM bookings WHERE user_id = users.id AND LOWER(status) = 'completed') AS completed_bookings
               FROM users WHERE user_id = %s OR id = %s""",
            (user_id_int, user_id_int)
        )
        user = cur.fetchone()
        if not user:
            return jsonify({'error': 'User not found'}), 404
        d = dict(user)
        d['has_password'] = bool(d.get('password'))
        d.pop('password', None)
        d['loyalty_points'] = int(d.get('loyalty_points') or 0)
        d['is_verified'] = int(d.get('is_verified') or 0)
        completed = int(d.get('completed_bookings') or 0)
        d['completed_bookings'] = completed

        # Check regular qualification
        cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify')")
        reg_settings = {s['key']: s['value'] for s in cur.fetchall()}
        min_bk = int(reg_settings.get('regular_customer_min_bookings', '3') or 3)
        auto_qual = reg_settings.get('regular_customer_auto_qualify', 'true').lower() == 'true'

        is_reg = bool(d.get('regular_customer_manual')) or (auto_qual and completed >= min_bk)
        d['is_regular_customer'] = is_reg
        d['regular_customer_manual'] = bool(d.get('regular_customer_manual'))
        d['violation_strikes'] = int(d.get('violation_strikes') or 0)
        d['violation_commitment_fee_required'] = bool(d.get('violation_commitment_fee_required'))
        d['violation_permanently_restricted'] = bool(d.get('violation_permanently_restricted'))
        if d.get('violation_last_at'):
            d['violation_last_at'] = str(d['violation_last_at'])
        if d.get('booking_suspension_until'):
            d['booking_suspension_until'] = str(d['booking_suspension_until'])

        if d.get('license_expiry'):
            d['license_expiry'] = str(d['license_expiry'])
        return jsonify(d), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/users/<int:user_id>', methods=['GET'])
@app.route('/api/users/<int:user_id>', methods=['GET'])
def get_user_by_id(user_id):
    """Get user profile by ID for admin customer profile preview."""
    try:
        cur = get_cursor()
        cur.execute(
            """SELECT id, full_name, email, phone, profile_picture, license_image_url,
                      is_verified, loyalty_points,
                      license_number, license_expiry, license_type,
                      COALESCE(is_regular_customer, false) AS is_regular_customer,
                      COALESCE(regular_customer_manual, false) AS regular_customer_manual,
                      (SELECT COUNT(*) FROM bookings WHERE user_id = users.id AND LOWER(status) = 'completed') AS completed_bookings
               FROM users WHERE id = %s""",
            (user_id,)
        )
        user = cur.fetchone()
        if not user:
            return jsonify({'error': 'User not found'}), 404
        d = dict(user)
        d['loyalty_points'] = int(d.get('loyalty_points') or 0)
        d['is_verified'] = int(d.get('is_verified') or 0)
        completed = int(d.get('completed_bookings') or 0)
        d['completed_bookings'] = completed

        # Check regular qualification
        cur.execute("SELECT key, value FROM settings WHERE key IN ('regular_customer_min_bookings', 'regular_customer_auto_qualify')")
        reg_settings = {s['key']: s['value'] for s in cur.fetchall()}
        min_bk = int(reg_settings.get('regular_customer_min_bookings', '3') or 3)
        auto_qual = reg_settings.get('regular_customer_auto_qualify', 'true').lower() == 'true'

        is_reg = bool(d.get('regular_customer_manual')) or (auto_qual and completed >= min_bk)
        d['is_regular_customer'] = is_reg
        d['regular_customer_manual'] = bool(d.get('regular_customer_manual'))
        d['violation_strikes'] = int(d.get('violation_strikes') or 0)
        d['violation_commitment_fee_required'] = bool(d.get('violation_commitment_fee_required'))
        d['violation_permanently_restricted'] = bool(d.get('violation_permanently_restricted'))
        if d.get('violation_last_at'):
            d['violation_last_at'] = str(d['violation_last_at'])
        if d.get('booking_suspension_until'):
            d['booking_suspension_until'] = str(d['booking_suspension_until'])

        # Add profile_picture_url alias for consistency
        d['profile_picture_url'] = d.get('profile_picture')
        # Add name alias for consistency
        d['name'] = d.get('full_name')
        if d.get('license_expiry'):
            d['license_expiry'] = str(d['license_expiry'])
        return jsonify(d), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/update-license-info', methods=['POST'])
@app.route('/api/user/update-license-info', methods=['POST'])
def update_license_info():
    """Update license details (number, expiry, type) and optionally upload a new license image."""
    user_id = request.form.get('user_id')
    if not user_id:
        return jsonify({'error': 'user_id is required'}), 400
    try:
        cur = get_cursor()
        license_number = str(request.form.get('license_number', '') or '').strip()[:30] or None
        license_expiry  = str(request.form.get('license_expiry', '') or '').strip()[:20] or None
        license_type    = str(request.form.get('license_type', '') or '').strip()[:30] or None

        license_url = None
        if 'license' in request.files:
            file = request.files['license']
            if file.filename:
                _img_err = reject_non_image(file, "Driver's license")
                if _img_err:
                    return _img_err
                filename = f"license_{user_id}_{int(datetime.now().timestamp())}.jpg"
                file_data = file.read()
                try:
                    supabase.storage.from_('uploads').upload(path=filename, file=file_data,
                        file_options={"content-type": "image/jpeg", "upsert": "true"})
                except Exception:
                    supabase.storage.from_('uploads').update(path=filename, file=file_data,
                        file_options={"content-type": "image/jpeg"})
                license_url = supabase.storage.from_('uploads').get_public_url(filename)

        if license_url:
            cur.execute(
                """UPDATE users SET license_number=%s, license_expiry=%s, license_type=%s,
                          license_image_url=%s, is_verified=1 WHERE id=%s""",
                (license_number, license_expiry, license_type, license_url, user_id)
            )
        else:
            cur.execute(
                "UPDATE users SET license_number=%s, license_expiry=%s, license_type=%s WHERE id=%s",
                (license_number, license_expiry, license_type, user_id)
            )
        commit_db()
        return jsonify({'message': 'License info updated'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/admin/bookings/<int:booking_id>/license-details', methods=['GET'])
@app.route('/api/admin/bookings/<int:booking_id>/license-details', methods=['GET'])
def get_booking_license_details(booking_id):
    try:
        cur = get_cursor()
        cur.execute("SELECT user_id FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({'error': 'Booking not found'}), 404
        user_id = b['user_id']

        # Try license_details table first
        cur.execute("SELECT * FROM license_details WHERE user_id = %s", (user_id,))
        details = cur.fetchone()

        if details:
            result = dict(details)
            result['user_id'] = user_id
            if not result.get('address'):
                result['address'] = result.get('issuing_country_state') or ''
            if result.get('expiry_date') and hasattr(result['expiry_date'], 'strftime'):
                result['expiry_date'] = result['expiry_date'].strftime('%Y-%m-%d')
            if result.get('date_of_birth') and hasattr(result['date_of_birth'], 'strftime'):
                result['date_of_birth'] = result['date_of_birth'].strftime('%Y-%m-%d')
            # Ensure consistent key name for frontend
            result['emergency_contact_relation'] = result.get('emergency_contact_relationship', '-')
            return jsonify(result), 200

        # Fall back to users table
        cur.execute("""
            SELECT full_name, license_number, license_expiry AS expiry_date,
                   license_image_url AS license_front_url
            FROM users WHERE id = %s
        """, (user_id,))
        user = cur.fetchone()
        if user and (user.get('license_number') or user.get('license_front_url') or user.get('full_name')):
            result = dict(user)
            result['user_id'] = user_id
            if result.get('expiry_date') and hasattr(result['expiry_date'], 'strftime'):
                result['expiry_date'] = result['expiry_date'].strftime('%Y-%m-%d')
            result['emergency_contact_relation'] = '-'
            result['emergency_contact_relationship'] = '-'
            result['license_back_url'] = None
            return jsonify(result), 200

        return jsonify({}), 200
    except Exception as e:
        print(f"Error fetching license details for booking {booking_id}:", e)
        return jsonify({'error': str(e)}), 500

@app.route('/admin/bookings/<int:booking_id>/payment-proof', methods=['GET'])
@app.route('/api/admin/bookings/<int:booking_id>/payment-proof', methods=['GET'])
def get_booking_payment_proof(booking_id):
    """Return all payment records (with proof images) for a booking."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, amount, method, reference_number, payment_proof, status
            FROM payments
            WHERE booking_id = %s
        """, (booking_id,))
        rows = cur.fetchall()
        result = []
        for row in rows:
            entry = dict(row)
            proof = entry.get('payment_proof') or ''
            if proof and not proof.startswith('http'):
                proof = f"https://autoride-booking-system.vercel.app/api/uploads/{proof}"
            entry['payment_proof_url'] = proof
            result.append(entry)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/users/<int:user_id>/license-details', methods=['GET'])
@app.route('/api/admin/users/<int:user_id>/license-details', methods=['GET'])
def get_user_license_details(user_id):
    try:
        cur = get_cursor()
        cur.execute("SELECT * FROM license_details WHERE user_id = %s", (user_id,))
        details = cur.fetchone()
        if not details:
            return jsonify({}), 200
        details = dict(details)
        if not details.get('address'):
            details['address'] = details.get('issuing_country_state') or ''
        if details.get('expiry_date') and hasattr(details['expiry_date'], 'strftime'):
            details['expiry_date'] = details['expiry_date'].strftime('%Y-%m-%d')
        if details.get('date_of_birth') and hasattr(details['date_of_birth'], 'strftime'):
            details['date_of_birth'] = details['date_of_birth'].strftime('%Y-%m-%d')
        return jsonify(details), 200
    except Exception as e:
        print(f"Error fetching license details for user {user_id}:", e)
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/user/license-details-test', methods=['GET'])
@app.route('/api/user/license-details-test', methods=['GET'])
def test_license_details():
    """Test endpoint to verify the deployment is working."""
    return jsonify({
        'status': 'ok',
        'message': 'License details endpoint is working',
        'timestamp': str(datetime.now()),
        'version': '2.0'
    }), 200

@app.route('/user/license-details', methods=['GET'])
@app.route('/api/user/license-details', methods=['GET'])
def get_license_details():
    """Get the full driver's license details for a user."""
    try:
        user_id = request.args.get('user_id')
        
        # Enhanced debugging for parameter validation
        debug_info = {
            'received_user_id': user_id,
            'user_id_type': type(user_id).__name__,
            'user_id_length': len(user_id) if user_id else 0,
            'request_args': dict(request.args),
            'method': request.method
        }
        
        if not user_id or str(user_id).strip() == '':
            return jsonify({
                'error': 'user_id required or empty',
                'debug': debug_info
            }), 400
        try:
            user_id_int = int(str(user_id).strip())
            if user_id_int <= 0:
                return jsonify({
                    'error': 'user_id must be a positive integer',
                    'debug': debug_info
                }), 400
            user_id = user_id_int
        except (ValueError, TypeError, AttributeError):
            return jsonify({
                'error': 'user_id must be a valid number',
                'debug': debug_info
            }), 400
        
        # Ultra-safe approach: minimal response
        response_data = {
            'user_id': user_id_int,
            'status': 'checking',
            'table_exists': False,
            'has_data': False,
            'debug': debug_info
        }
        
        try:
            cur = get_cursor()
            
            # Check if table exists with minimal query
            cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'license_details' LIMIT 1")
            table_exists = cur.fetchone()
            response_data['table_exists'] = bool(table_exists)
            
            if not table_exists:
                # Create table immediately if it doesn't exist
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS license_details (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER REFERENCES users(id) UNIQUE,
                        full_name VARCHAR(100),
                        date_of_birth DATE,
                        license_number VARCHAR(50),
                        expiry_date DATE,
                        issuing_country_state VARCHAR(50),
                        license_class VARCHAR(20),
                        emergency_contact_name VARCHAR(100),
                        emergency_contact_phone VARCHAR(20),
                        emergency_contact_relationship VARCHAR(50),
                        license_front_url TEXT,
                        license_back_url TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                commit_db()
                response_data['table_created'] = True
                response_data['table_exists'] = True
            
            # Simple check for data existence
            cur.execute("SELECT COUNT(*) as count FROM license_details WHERE user_id = %s LIMIT 1", (user_id_int,))
            count_result = cur.fetchone()
            has_data = count_result and count_result['count'] > 0
            response_data['has_data'] = has_data
            
            if has_data:
                # Get data with strict limits
                cur.execute("""
                    SELECT user_id, user_id AS id, 
                           SUBSTRING(full_name, 1, 100) as full_name,
                           date_of_birth::text as date_of_birth, 
                           SUBSTRING(license_number, 1, 50) as license_number,
                           expiry_date::text as expiry_date,
                           COALESCE(address, issuing_country_state, '') as address,
                           COALESCE(address, issuing_country_state, '') as issuing_country_state,
                           SUBSTRING(license_class, 1, 50) as license_class,
                           SUBSTRING(emergency_contact_name, 1, 100) as emergency_contact_name,
                           SUBSTRING(emergency_contact_phone, 1, 50) as emergency_contact_phone,
                           SUBSTRING(emergency_contact_relationship, 1, 50) as emergency_contact_relationship,
                           license_front_url,
                           license_back_url,
                           created_at::text as created_at,
                           updated_at::text as updated_at
                    FROM license_details 
                    WHERE user_id = %s 
                    LIMIT 1
                """, (user_id_int,))
                
                row = cur.fetchone()
                if row:
                    data = dict(row)
                    if not data.get('address'):
                        data['address'] = data.get('issuing_country_state') or ''
                    data['issuing_country_state'] = data.get('address') or ''
                    # Ensure all values are safe and handle None dates
                    for key, value in data.items():
                        if key not in ('license_front_url', 'license_back_url', 'license_image_url', 'address', 'issuing_country_state') and isinstance(value, str) and len(value) > 100:
                            data[key] = value[:97] + "..."
                        elif value is None:
                            data[key] = None
                    
                    # Add fallback license_image_url from users table for admin mobile compatibility
                    try:
                        cur.execute("SELECT license_image_url FROM users WHERE id = %s", (user_id_int,))
                        user_row = cur.fetchone()
                        if user_row and user_row.get('license_image_url'):
                            data['license_image_url'] = user_row['license_image_url']
                            print(f"Added fallback license_image_url: {data['license_image_url']}")
                        else:
                            data['license_image_url'] = ""
                    except Exception as fallback_err:
                        print(f"Fallback license_image_url fetch error: {fallback_err}")
                        data['license_image_url'] = ""
                    
                    response_data['data'] = data
            
        except Exception as db_error:
            error_msg = str(db_error)[:100]  # Limit error message
            response_data['db_error'] = error_msg
            
        finally:
            if 'cur' in locals():
                cur.close()
        
        # Ensure response is never too large
        import json
        import datetime
        
        def safe_serialize(obj):
            if isinstance(obj, (datetime.date, datetime.datetime)):
                return obj.isoformat()
            raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")
        
        try:
            response_json = json.dumps(response_data, default=safe_serialize)
            if len(response_json) > 10000:  # 10KB limit
                return jsonify({
                    'error': 'Response too large',
                    'user_id': user_id,
                    'table_exists': response_data.get('table_exists', False)
                }), 413
        except Exception as json_err:
            return jsonify({
                'error': f'JSON serialization error: {str(json_err)[:100]}',
                'user_id': user_id
            }), 500
        
        return jsonify(response_data), 200
        
    except Exception as e:
        # Ultimate fallback - minimal response
        error_msg = str(e)[:50]  # Very short error
        return jsonify({
            'error': error_msg,
            'user_id': request.args.get('user_id', 'unknown'),
            'debug': {
                'received_args': dict(request.args),
                'method': request.method,
                'error_type': type(e).__name__
            }
        }), 500

@app.route('/user/license-details', methods=['POST'])
@app.route('/api/user/license-details', methods=['POST'])
def save_license_details():
    """Save or update full driver's license details."""
    user_id = request.form.get('user_id')
    if not user_id:
        return jsonify({'error': 'user_id is required'}), 400
        
    try:
        cur = get_cursor()

        # Check user profile completion: first/full name, phone, and profile picture
        cur.execute("SELECT first_name, last_name, full_name, phone, profile_picture FROM users WHERE id = %s", (user_id,))
        u_profile = cur.fetchone()
        if not u_profile:
            return jsonify({'error': 'User not found'}), 404

        # Check whether Super Admin requires live selfie / profile picture
        cur.execute("SELECT value FROM settings WHERE key = 'require_live_selfie'")
        req_selfie_row = cur.fetchone()
        req_selfie = (req_selfie_row.get('value', 'true') if req_selfie_row else 'true').lower() == 'true'

        missing_fields = []
        p_name = (u_profile.get('first_name') or u_profile.get('full_name') or '').strip()
        p_phone = (u_profile.get('phone') or '').strip()
        p_pic = (u_profile.get('profile_picture') or '').strip()

        if not p_name:
            missing_fields.append('Full Name')
        if not p_phone or len(p_phone) < 7:
            missing_fields.append('Phone Number')
        if req_selfie and (not p_pic or p_pic in ('null', 'undefined')):
            missing_fields.append('Profile Picture')

        if missing_fields:
            return jsonify({
                'error': f"Please complete your profile ({', '.join(missing_fields)}) before submitting driver's license."
            }), 400
        
        # Ensure the license_details table exists
        cur.execute("""
            CREATE TABLE IF NOT EXISTS license_details (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) UNIQUE,
                full_name VARCHAR(255),
                date_of_birth DATE,
                license_number VARCHAR(100),
                expiry_date DATE,
                issuing_country_state VARCHAR(100),
                license_class VARCHAR(50),
                emergency_contact_name VARCHAR(255),
                emergency_contact_phone VARCHAR(50),
                emergency_contact_relationship VARCHAR(100),
                license_front_url TEXT,
                license_back_url TEXT,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            )
        """)
        commit_db()
        
        # Get form data with length limits
        full_name = (request.form.get('full_name', '') or '')[:255]
        date_of_birth = request.form.get('date_of_birth', '') or None
        license_number = (request.form.get('license_number', '') or '')[:100]
        expiry_date = request.form.get('expiry_date', '') or None
        address = (request.form.get('address', '') or request.form.get('issuing_country_state', '') or '')[:255]
        issuing_country_state = address[:100]
        license_class = (request.form.get('license_class', '') or '')[:50]
        emergency_contact_name = (request.form.get('emergency_contact_name', '') or '')[:255]
        emergency_contact_phone = (request.form.get('emergency_contact_phone', '') or '')[:50]
        emergency_contact_relationship = (request.form.get('emergency_contact_relationship', '') or '')[:100]

        # 1. Validate LTO License Number
        ok_lic, err_lic, license_number = _validate_lto_license_py(license_number)
        if not ok_lic:
            return jsonify({"error": err_lic, "message": err_lic}), 400

        # 2. Validate Expiry Date (> today and <= 10 years from today)
        ok_exp, err_exp = _validate_license_expiry_py(expiry_date)
        if not ok_exp:
            return jsonify({"error": err_exp, "message": err_exp}), 400

        # 3. Validate Date of Birth (age 18..75)
        ok_dob, err_dob = _validate_driver_dob_py(date_of_birth)
        if not ok_dob:
            return jsonify({"error": err_dob, "message": err_dob}), 400

        # 4. Validate Name on License
        ok_name, err_name, full_name = _validate_person_name_py(full_name, "Name on License", required=True, require_full=True)
        if not ok_name:
            return jsonify({"error": err_name, "message": err_name}), 400

        # 5. Validate Residential Address
        ok_addr, err_addr, address = _validate_address_py(address, "Residential Address", min_len=5, max_len=150)
        if not ok_addr:
            return jsonify({"error": err_addr, "message": err_addr}), 400
        issuing_country_state = address[:100]

        # Check if emergency contact is strictly required
        cur.execute("SELECT value FROM settings WHERE key = 'require_emergency_contact'")
        em_row = cur.fetchone()
        require_em = (em_row['value'] == 'true') if em_row else True

        if require_em or emergency_contact_name.strip() or emergency_contact_phone.strip():
            ok_emn, err_emn, emergency_contact_name = _validate_person_name_py(
                emergency_contact_name, "Emergency Contact Name", required=require_em, require_full=True
            )
            if not ok_emn:
                return jsonify({"error": err_emn, "message": err_emn}), 400

            if emergency_contact_name and emergency_contact_name.lower() == full_name.lower():
                msg = "Emergency contact must be a different person from the driver."
                return jsonify({"error": msg, "message": msg}), 400

            ok_emp, err_emp, emergency_contact_phone = _validate_phone_ph_py(
                emergency_contact_phone, "Emergency Contact Phone"
            )
            if not ok_emp:
                return jsonify({"error": err_emp, "message": err_emp}), 400

            if p_phone and emergency_contact_phone == p_phone:
                msg = "Emergency contact phone number cannot be the same as your own phone number."
                return jsonify({"error": msg, "message": msg}), 400

        front_url = (request.form.get('license_front_url', '') or '')[:1000]  # Limit URL length
        back_url = (request.form.get('license_back_url', '') or '')[:1000]   # Limit URL length

        # Handle file uploads if present with size limits
        def upload_img(file_key, prefix):
            if file_key in request.files and request.files[file_key].filename:
                file = request.files[file_key]
                if not is_allowed_image(file):
                    raise ValueError(f"File {file_key} must be an image file (jpg, png, gif, webp).")
                
                # Check file size (max 5MB)
                file.seek(0, 2)  # Seek to end
                file_size = file.tell()
                file.seek(0)  # Reset to beginning
                
                if file_size > 5 * 1024 * 1024:  # 5MB limit
                    raise ValueError(f"File {file_key} is too large. Maximum size is 5MB.")
                
                filename = f"{prefix}_{user_id}_{int(datetime.now().timestamp())}.jpg"
                file_data = file.read()
                
                # Try multiple upload methods - Supabase might be misconfigured
                try:
                    # Method 1: Standard Supabase upload
                    result = supabase.storage.from_('uploads').upload(
                        path=filename, 
                        file=file_data, 
                        file_options={"content-type": "image/jpeg", "upsert": "true"}
                    )
                    url = supabase.storage.from_('uploads').get_public_url(filename)
                    print(f"Supabase upload success: {url}")
                    return url
                except Exception as upload_err:
                    print(f"Supabase upload failed: {upload_err}")
                    
                    # Method 2: Try manual Supabase API call with service key
                    try:
                        import urllib.request as _urlreq
                        import urllib.error as _urlerr
                        from config import SUPABASE_URL, SUPABASE_SERVICE_KEY
                        
                        _auth_headers = {
                            'Authorization': f'Bearer {SUPABASE_SERVICE_KEY}',
                            'apikey': SUPABASE_SERVICE_KEY
                        }
                        
                        # Direct upload to Supabase storage
                        supa_path = f"uploads/{filename}"
                        _upload_req = _urlreq.Request(
                            f"{SUPABASE_URL}/storage/v1/object/{supa_path}",
                            method='POST',
                            data=file_data,
                            headers={**_auth_headers, 'Content-Type': 'image/jpeg', 'x-upsert': 'true'}
                        )
                        
                        with _urlreq.urlopen(_upload_req, timeout=15) as _resp:
                            if _resp.status in (200, 201):
                                url = f"{SUPABASE_URL}/storage/v1/object/public/uploads/{filename}"
                                print(f"Manual Supabase upload success: {url}")
                                return url
                    except Exception as manual_err:
                        print(f"Manual Supabase upload failed: {manual_err}")
                        
                    # Method 3: Save to local uploads folder as fallback
                    try:
                        import os
                        upload_dir = os.path.join(os.path.dirname(__file__), 'static', 'uploads')
                        os.makedirs(upload_dir, exist_ok=True)
                        
                        local_path = os.path.join(upload_dir, filename)
                        with open(local_path, 'wb') as f:
                            f.write(file_data)
                        
                        # Return relative URL for local storage
                        url = f"/static/uploads/{filename}"
                        print(f"Local upload fallback: {url}")
                        return url
                    except Exception as local_err:
                        print(f"Local upload fallback failed: {local_err}")
                        
                    # Method 4: Return placeholder URL to prevent complete failure
                    placeholder_url = f"/uploads/placeholder_{prefix}_{user_id}.jpg"
                    print(f"Upload failed, using placeholder: {placeholder_url}")
                    return placeholder_url
                    
            return None

        try:
            new_front = upload_img('license_front_file', 'license_front')
            if new_front: front_url = new_front
            
            new_back = upload_img('license_back_file', 'license_back')
            if new_back: back_url = new_back
        except ValueError as ve:
            return jsonify({'error': str(ve)}), 413  # Payload too large
        except Exception as upload_err:
            print(f"Upload error: {upload_err}")
            # Continue without failing the entire request

        # Check if record exists using user_id (guaranteed to exist on license_details)
        cur.execute("SELECT user_id FROM license_details WHERE user_id = %s", (user_id,))
        exists = cur.fetchone()


        if exists:
            cur.execute("""
                UPDATE license_details SET
                    full_name=%s, date_of_birth=%s, license_number=%s, expiry_date=%s,
                    address=%s, issuing_country_state=%s, license_class=%s, emergency_contact_name=%s,
                    emergency_contact_phone=%s, emergency_contact_relationship=%s,
                    license_front_url=%s, license_back_url=%s, updated_at=CURRENT_TIMESTAMP
                WHERE user_id=%s
            """, (full_name, date_of_birth, license_number, expiry_date, 
                  address, issuing_country_state, license_class, emergency_contact_name, 
                  emergency_contact_phone, emergency_contact_relationship, 
                  front_url, back_url, user_id))
        else:
            cur.execute("""
                INSERT INTO license_details (
                    user_id, full_name, date_of_birth, license_number, expiry_date,
                    address, issuing_country_state, license_class, emergency_contact_name,
                    emergency_contact_phone, emergency_contact_relationship,
                    license_front_url, license_back_url
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (user_id, full_name, date_of_birth, license_number, 
                  expiry_date, address, issuing_country_state, license_class, 
                  emergency_contact_name, emergency_contact_phone, 
                  emergency_contact_relationship, front_url, back_url))
            
        # Update user verification status and sync license info to users table
        cur.execute("""
            UPDATE users 
            SET is_verified = 1, 
                license_number = %s, 
                license_expiry = %s, 
                license_image_url = %s 
            WHERE id = %s
        """, (license_number, expiry_date, front_url, user_id))
        commit_db()

        # Notify admins (with error handling to prevent notification failures from breaking the main flow)
        try:
            cur.execute("SELECT full_name FROM users WHERE id = %s LIMIT 1", (user_id,))
            u = cur.fetchone()
            uname = (u['full_name'] if u else f'User #{user_id}')[:100]  # Limit name length
            notification_service.notify_admins_inapp(
                "License Details Updated",
                f"{uname} has submitted/updated their driver's license details and is awaiting verification.",
                'admin_license_upload',
                type='license',
                user_id=user_id
            )
        except Exception as notif_err:
            print(f"License details admin notification error: {notif_err}")
            # Don't fail the main request due to notification errors

        return jsonify({
            'message': 'License details saved successfully', 
            'is_verified': 1,
            'user_id': user_id
        }), 200
        
    except Exception as e:
        # Return minimal error to prevent large payloads
        error_msg = str(e)[:200]  # Limit error message length
        print(f"License details save error: {e}")
        return jsonify({'error': error_msg}), 500
    finally:
        if 'cur' in locals(): 
            cur.close()


# Restore admin FCM token function with unique function name to prevent Flask conflicts
@app.route('/admin/fcm-token', methods=['POST'])
@app.route('/api/admin/fcm-token', methods=['POST'])
def register_admin_device_fcm_token():
    """Register or update an admin's FCM device token for push notifications.
    Admin accounts are in the users table (role=admin/super_admin).
    """
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id')
    fcm_token = data.get('fcm_token')
    if not admin_id or not fcm_token:
        return jsonify({'error': 'admin_id and fcm_token are required'}), 400
    try:
        cur = get_cursor()
        # Ensure fcm_token column exists (auto-migrate if needed)
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS fcm_token TEXT")
            commit_db()
        except Exception:
            pass  # Column already exists or can't alter
        # Clear this token from any other admin/user first
        cur.execute(
            "UPDATE users SET fcm_token = NULL WHERE fcm_token = %s AND id != %s",
            (fcm_token, int(admin_id))
        )
        cur.execute(
            "UPDATE users SET fcm_token = %s WHERE id = %s AND role IN ('admin', 'super_admin')",
            (fcm_token, int(admin_id))
        )
        commit_db()
        print(f"[FCM] Admin {admin_id} token saved OK")
        return jsonify({'message': 'Admin FCM token registered'}), 200
    except Exception as e:
        print(f"[FCM] Admin FCM token save error: {e}")
        # Try fallback: upsert via separate statement
        try:
            cur2 = get_cursor()
            cur2.execute(
                "UPDATE users SET fcm_token = NULL WHERE fcm_token = %s AND id != %s",
                (fcm_token, int(admin_id))
            )
            cur2.execute(
                "UPDATE users SET fcm_token = %s WHERE id = %s",
                (fcm_token, int(admin_id))
            )
            commit_db()
            cur2.close()
            print(f"[FCM] Admin {admin_id} token saved via fallback")
            return jsonify({'message': 'Admin FCM token registered (fallback)'}), 200
        except Exception as e2:
            print(f"[FCM] Admin FCM fallback error: {e2}")
            return jsonify({'error': str(e2)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/fcm-token', methods=['POST'])
@app.route('/api/user/fcm-token', methods=['POST'])
def register_user_fcm_token():
    """Register or update a user's FCM device token for push notifications.
    Request body: { "user_id": int, "fcm_token": str }
    """
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    fcm_token = data.get('fcm_token')
    if not user_id or not fcm_token:
        return jsonify({'error': 'user_id and fcm_token are required'}), 400
    try:
        cur = get_cursor()
        # Ensure fcm_token column exists (auto-migrate if needed)
        try:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS fcm_token TEXT")
            commit_db()
        except Exception:
            pass  # Column already exists or can't alter

        # Revoke this token from any OTHER user so only this active user has it
        cur.execute(
            "UPDATE users SET fcm_token = NULL WHERE fcm_token = %s AND id != %s",
            (fcm_token, int(user_id))
        )
        cur.execute(
            "UPDATE users SET fcm_token = %s WHERE id = %s",
            (fcm_token, int(user_id))
        )
        commit_db()
        print(f"[FCM] User {user_id} token saved OK (unassigned from other accounts)")
        return jsonify({'message': 'FCM token registered'}), 200
    except Exception as e:
        print(f"[FCM] User FCM token save error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/user/fcm-token/clear', methods=['POST'])
@app.route('/api/user/fcm-token/clear', methods=['POST'])
def clear_user_fcm_token():
    """Clear FCM device token on logout for user or device"""
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    fcm_token = data.get('fcm_token')
    if not user_id and not fcm_token:
        return jsonify({'message': 'Nothing to clear'}), 200
    try:
        cur = get_cursor()
        if user_id and fcm_token:
            cur.execute("UPDATE users SET fcm_token = NULL WHERE id = %s OR fcm_token = %s", (int(user_id), fcm_token))
        elif user_id:
            cur.execute("UPDATE users SET fcm_token = NULL WHERE id = %s", (int(user_id),))
        elif fcm_token:
            cur.execute("UPDATE users SET fcm_token = NULL WHERE fcm_token = %s", (fcm_token,))
        commit_db()
        print(f"[FCM] Cleared token on logout: user_id={user_id}")
        return jsonify({'message': 'FCM token cleared successfully'}), 200
    except Exception as e:
        print(f"[FCM] Clear token error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


# ---------------------------------------------------------------------------
# In-App Notification Endpoints
# ---------------------------------------------------------------------------

@app.route('/debug/admin-fcm-check', methods=['GET'])
@app.route('/api/debug/admin-fcm-check', methods=['GET'])
def debug_admin_fcm_check():
    """Debug: check admin FCM tokens and test push."""
    try:
        cur = get_cursor()
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'admins' ORDER BY ordinal_position")
        columns = [r['column_name'] for r in cur.fetchall()]
        cur.execute("SELECT * FROM admins LIMIT 5")
        admins = [dict(r) for r in cur.fetchall()]
        for a in admins:
            a.pop('password', None)
            a.pop('password_hash', None)
        return jsonify({'columns': columns, 'admins': admins}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/test-push', methods=['POST'])
@app.route('/api/debug/test-push', methods=['POST'])
def debug_test_push():
    """Debug: send a test push notification to an admin by admin_id (users.id)."""
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id')
    if not admin_id:
        return jsonify({'error': 'admin_id required'}), 400
    try:
        cur = get_cursor()
        cur.execute(
            "SELECT id, full_name, fcm_token FROM users WHERE id = %s AND role IN ('admin', 'super_admin')",
            (int(admin_id),)
        )
        admin = cur.fetchone()
        if not admin:
            return jsonify({'error': 'Admin not found in users table'}), 404
        if not admin.get('fcm_token'):
            return jsonify({'error': 'No FCM token registered for this admin', 'admin_id': admin_id}), 400
        from notifications import fcm_service
        ok = fcm_service.send_push(admin['fcm_token'], 'Test Notification', 'Push notifications are working!')
        return jsonify({'success': ok, 'admin_id': admin_id, 'token_prefix': admin['fcm_token'][:20] + '...'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/test-user-push', methods=['POST'])
@app.route('/api/debug/test-user-push', methods=['POST'])
def debug_test_user_push():
    """
    Debug: send a test push notification to a customer by user_id.
    Body: { "user_id": int, "title": "optional", "body": "optional" }
    Also returns diagnostic info about token and FCM config.
    """
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    if not user_id:
        return jsonify({'error': 'user_id required'}), 400
    try:
        import os
        cur = get_cursor()
        cur.execute("SELECT id, full_name, fcm_token FROM users WHERE id = %s", (int(user_id),))
        user = cur.fetchone()
        if not user:
            return jsonify({'error': 'User not found'}), 404

        token = user.get('fcm_token')
        has_sa  = bool(os.environ.get('FIREBASE_SERVICE_ACCOUNT'))
        has_key = bool(os.environ.get('FCM_SERVER_KEY') or getattr(__import__('config'), 'FCM_SERVER_KEY', None))

        diag = {
            'user_id': user_id,
            'full_name': user.get('full_name'),
            'has_token': bool(token),
            'token_prefix': (token[:20] + '...') if token else None,
            'has_firebase_service_account_env': has_sa,
            'has_fcm_server_key': has_key,
        }

        if not token:
            return jsonify({'error': 'No FCM token registered for this user', 'diag': diag}), 400

        from notifications import fcm_service
        title = data.get('title', 'Autoride Test')
        body  = data.get('body',  'Push notifications are working! ??')
        ok = fcm_service.send_push(token, title, body)
        diag['push_sent'] = ok
        return jsonify({'success': ok, 'diag': diag}), 200 if ok else 500
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/fcm-config', methods=['GET'])
@app.route('/api/debug/fcm-config', methods=['GET'])
def debug_fcm_config():
    """
    Check FCM configuration on the server without sending anything.
    Returns which credentials are present and whether the service account is valid.
    """
    import os
    sa_env = os.environ.get('FIREBASE_SERVICE_ACCOUNT', '')
    server_key = os.environ.get('FCM_SERVER_KEY', '')

    result = {
        'has_service_account_env': bool(sa_env),
        'service_account_length': len(sa_env),
        'has_server_key_env': bool(server_key),
        'server_key_prefix': (server_key[:10] + '...') if server_key else None,
    }

    # Try parsing the service account JSON
    if sa_env:
        try:
            import json
            sa = json.loads(sa_env)
            result['sa_project_id']    = sa.get('project_id', 'missing')
            result['sa_client_email']  = sa.get('client_email', 'missing')
            result['sa_has_private_key'] = bool(sa.get('private_key'))
            result['sa_valid_json']    = True
        except Exception as e:
            result['sa_valid_json']  = False
            result['sa_parse_error'] = str(e)
    else:
        # Check for local file fallback
        import os as _os
        sa_path = _os.path.join(_os.path.dirname(__file__), 'firebase-service-account.json')
        result['local_sa_file_exists'] = _os.path.exists(sa_path)

    # Try getting an access token (no push sent)
    try:
        from notifications import fcm_service
        token = fcm_service._get_access_token()
        result['can_get_access_token'] = bool(token)
    except Exception as e:
        result['can_get_access_token'] = False
        result['access_token_error']   = str(e)

    return jsonify(result), 200


@app.route('/debug/admins-schema-check', methods=['GET'])
@app.route('/api/debug/admins-schema-check', methods=['GET'])
def debug_admins_schema_check():
    """
    Diagnose why admins table appears empty.
    Forces SET search_path = public, then reports:
      - current DB, user, search_path
      - all schemas that contain an 'admins' table
      - row count in public.admins
      - up to 5 rows (passwords redacted)
    """
    try:
        cur = get_cursor()
        # Force the correct schema so we always hit the right table
        cur.execute("SET search_path = public")

        # Report connection identity
        cur.execute("SELECT current_database() AS db, current_user AS usr, current_setting('search_path') AS sp")
        conn_info = dict(cur.fetchone())

        # Find every schema that has an 'admins' table
        cur.execute("""
            SELECT table_schema, table_name
            FROM information_schema.tables
            WHERE table_name = 'admins'
            ORDER BY table_schema
        """)
        table_locations = [dict(r) for r in cur.fetchall()]

        # Count rows in public.admins explicitly
        cur.execute("SELECT COUNT(*) AS cnt FROM public.admins")
        row_count = cur.fetchone()['cnt']

        # Fetch up to 5 rows
        cur.execute("SELECT * FROM public.admins LIMIT 5")
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            r.pop('password', None)
            r.pop('password_hash', None)

        # Also grab column list
        cur.execute("""
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'admins'
            ORDER BY ordinal_position
        """)
        columns = [dict(r) for r in cur.fetchall()]

        return jsonify({
            'connection': conn_info,
            'admins_table_found_in_schemas': table_locations,
            'public_admins_row_count': row_count,
            'columns': columns,
            'sample_rows': rows,
        }), 200
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/debug/fix-admin-fcm', methods=['POST'])
@app.route('/api/debug/fix-admin-fcm', methods=['POST'])
def debug_fix_admin_fcm():
    """
    Directly write an FCM token to the admins table in public schema.
    Bypasses any Vercel function-level caching of migration state.

    Body (JSON):
      { "admin_id": <int>,       -- use EITHER admin_id OR username
        "username":  <str>,
        "fcm_token": <str> }

    Returns the updated admin row (password redacted).
    """
    data = request.get_json(silent=True) or {}
    fcm_token = (data.get('fcm_token') or '').strip()
    admin_id  = data.get('admin_id')
    username  = (data.get('username') or '').strip()

    if not fcm_token:
        return jsonify({'error': 'fcm_token is required'}), 400
    if not admin_id and not username:
        return jsonify({'error': 'admin_id or username is required'}), 400

    try:
        cur = get_cursor()
        cur.execute("SET search_path = public")

        # Resolve admin_id from username if needed
        if not admin_id:
            cur.execute("SELECT id FROM public.admins WHERE username = %s", (username,))
            row = cur.fetchone()
            if not row:
                return jsonify({'error': f'Admin with username "{username}" not found in public.admins'}), 404
            admin_id = row['id']
        else:
            admin_id = int(admin_id)

        # Ensure fcm_token column exists (safe ALTER for older schemas)
        cur.execute("""
            ALTER TABLE public.admins
            ADD COLUMN IF NOT EXISTS fcm_token TEXT DEFAULT NULL
        """)
        commit_db()

        # Write the token
        cur.execute(
            "UPDATE public.admins SET fcm_token = %s WHERE id = %s",
            (fcm_token, admin_id)
        )
        rows_updated = cur.rowcount
        commit_db()

        if rows_updated == 0:
            return jsonify({'error': f'No admin found with id={admin_id} in public.admins'}), 404

        # Return updated row
        cur.execute("SELECT * FROM public.admins WHERE id = %s", (admin_id,))
        updated = dict(cur.fetchone())
        updated.pop('password', None)
        updated.pop('password_hash', None)

        return jsonify({
            'success': True,
            'rows_updated': rows_updated,
            'admin': updated,
        }), 200
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
    finally:
        if 'cur' in locals():
            cur.close()


@app.route('/debug/booking-info/<int:booking_id>', methods=['GET'])
@app.route('/api/debug/booking-info/<int:booking_id>', methods=['GET'])
def debug_booking_info(booking_id):
    """Debug: show booking user_id and whether that user exists."""
    try:
        cur = get_cursor()
        cur.execute("SELECT id, user_id, status FROM bookings WHERE id = %s", (booking_id,))
        booking = cur.fetchone()
        if not booking:
            return jsonify({'error': 'Booking not found'}), 404
        cur.execute("SELECT id, full_name FROM users WHERE id = %s", (booking['user_id'],))
        user = cur.fetchone()
        return jsonify({
            'booking_id': booking_id,
            'booking_user_id': booking['user_id'],
            'booking_status': booking['status'],
            'user_exists': user is not None,
            'user_name': user['full_name'] if user else None
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/fix-old-admin-notifications', methods=['POST'])
@app.route('/api/debug/fix-old-admin-notifications', methods=['POST'])
def fix_old_admin_notifications():
    """One-time fix: assign old notifications (admin_id=null, user_id=null) to all admin users."""
    try:
        cur = get_cursor()
        # Get all admin user IDs
        cur.execute("SELECT id FROM users WHERE role IN ('admin', 'super_admin')")
        admin_ids = [r['id'] for r in cur.fetchall()]
        if not admin_ids:
            return jsonify({'error': 'No admin users found'}), 404

        # Get all orphaned admin notifications (admin_id null, user_id null, type starts with admin_)
        cur.execute("""
            SELECT id, title, message, type, created_at
            FROM notifications
            WHERE admin_id IS NULL AND user_id IS NULL
            AND type LIKE 'admin_%'
        """)
        orphaned = cur.fetchall()

        inserted = 0
        for notif in orphaned:
            for admin_id in admin_ids:
                cur.execute("""
                    INSERT INTO notifications (user_id, admin_id, title, message, type, created_at)
                    VALUES (NULL, %s, %s, %s, %s, %s)
                """, (admin_id, notif['title'], notif['message'], notif['type'], notif['created_at']))
                inserted += 1

        commit_db()
        return jsonify({
            'orphaned_found': len(orphaned),
            'admin_ids': admin_ids,
            'notifications_inserted': inserted,
            'message': f'Created {inserted} admin notification copies for {len(admin_ids)} admins'
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/admin-users-check', methods=['GET'])
@app.route('/api/debug/admin-users-check', methods=['GET'])
def debug_admin_users_check():
    """Debug: check which users have admin/super_admin role."""
    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, role FROM users WHERE role IN ('admin', 'super_admin') ORDER BY id")
        admins = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) as total FROM notifications WHERE admin_id IS NOT NULL")
        admin_notif_count = cur.fetchone()['total']
        cur.execute("SELECT COUNT(*) as total FROM notifications WHERE admin_id IS NULL")
        user_notif_count = cur.fetchone()['total']
        return jsonify({
            'admin_users': admins,
            'admin_user_count': len(admins),
            'notifications_with_admin_id': admin_notif_count,
            'notifications_with_null_admin_id': user_notif_count
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/notifications-check', methods=['GET'])
@app.route('/api/debug/notifications-check', methods=['GET'])
def debug_notifications_check():
    """Debug endpoint to check if notifications table exists and has rows."""
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT EXISTS (
                SELECT FROM information_schema.tables
                WHERE table_name = 'notifications'
            ) as table_exists
        """)
        table_exists = cur.fetchone()['table_exists']
        if not table_exists:
            return jsonify({'table_exists': False, 'message': 'notifications table does not exist'}), 200
        cur.execute("SELECT COUNT(*) as total FROM notifications")
        total = cur.fetchone()['total']
        cur.execute("SELECT id, user_id, admin_id, title, type, created_at FROM notifications ORDER BY created_at DESC LIMIT 10")
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            if r.get('created_at'):
                r['created_at'] = r['created_at'].isoformat()
        return jsonify({'table_exists': True, 'total': total, 'last_10': rows}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/test-notification', methods=['GET', 'POST'])
@app.route('/api/debug/test-notification', methods=['GET', 'POST'])
def debug_test_notification():
    """Debug endpoint to directly test inserting a notification row."""
    try:
        # Get user_id from query param, body, or auto-detect from DB
        user_id = request.args.get('user_id') or (request.get_json(silent=True) or {}).get('user_id')
        cur = get_cursor()
        if not user_id:
            # Auto-detect: use the first user in the DB
            cur.execute("SELECT id FROM users ORDER BY id LIMIT 1")
            row = cur.fetchone()
            if not row:
                return jsonify({'success': False, 'error': 'No users found in database'}), 500
            user_id = row['id']
        else:
            try:
                user_id = int(user_id)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': f'Invalid user_id: {user_id}'}), 400

        cur.execute(
            "INSERT INTO notifications (user_id, admin_id, title, message, type) VALUES (%s, NULL, %s, %s, %s) RETURNING id",
            (user_id, 'Test Notification', 'This is a test notification', 'test')
        )
        new_id = cur.fetchone()['id']
        commit_db()
        return jsonify({'success': True, 'notification_id': new_id, 'user_id': user_id}), 200
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/notifications', methods=['GET'])
@app.route('/notifications/<int:user_id>', methods=['GET'])
@app.route('/api/notifications', methods=['GET'])
@app.route('/api/notifications/<int:user_id>', methods=['GET'])
def get_user_notifications_all(user_id=None):
    """Return all notifications for a customer ordered by created_at DESC."""
    target_id = user_id or request.args.get('user_id')
    if not target_id:
        return jsonify({'error': 'user_id is required'}), 400
    try:
        target_id = int(target_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'user_id must be an integer'}), 400
    try:
        cur = get_cursor()
        cur.execute(
            """
            SELECT notification_id, notification_id AS id, title, message, type, is_read, created_at
            FROM notifications
            WHERE user_id = %s
            ORDER BY created_at DESC
            """,
            (target_id,)
        )
        rows = cur.fetchall()

        result = []
        for row in rows:
            entry = dict(row)
            if entry.get('created_at'):
                entry['created_at'] = entry['created_at'].isoformat()
            result.append(entry)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/notifications/read-all', methods=['POST'])
@app.route('/api/notifications/read-all', methods=['POST'])
def mark_all_notifications_read():
    """Mark all notifications as read for a customer.
    Request body: { "user_id": int }
    """
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    if user_id is None:
        return jsonify({'error': 'user_id is required'}), 400
    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'user_id must be an integer'}), 400
    try:
        cur = get_cursor()
        cur.execute(
            "UPDATE notifications SET is_read = TRUE WHERE user_id = %s AND is_read = FALSE",
            (user_id,)
        )
        updated = cur.rowcount
        commit_db()
        return jsonify({'updated': updated}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/notifications/<int:notif_id>/read', methods=['POST'])
@app.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
def mark_notification_read(notif_id):
    """Mark a single notification as read.
    Request body: { "user_id": int }
    """
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    if user_id is None:
        return jsonify({'error': 'user_id is required'}), 400
    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'user_id must be an integer'}), 400
    try:
        cur = get_cursor()
        cur.execute(
            "SELECT id, user_id, title, message, type, is_read, created_at FROM notifications WHERE id = %s",
            (notif_id,)
        )
        notif = cur.fetchone()
        if not notif:
            return jsonify({'error': 'Notification not found'}), 404
        if notif['user_id'] != user_id:
            return jsonify({'error': 'Forbidden'}), 403
        cur.execute(
            "UPDATE notifications SET is_read = TRUE WHERE id = %s",
            (notif_id,)
        )
        commit_db()
        entry = dict(notif)
        entry['is_read'] = True
        if entry.get('created_at'):
            entry['created_at'] = entry['created_at'].isoformat()
        return jsonify(entry), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/notifications', methods=['GET'])
@app.route('/api/admin/notifications', methods=['GET'])
def get_admin_notifications():
    """Return all notifications for an admin ordered by created_at DESC.
    Admin accounts are stored in the users table (role=admin/super_admin),
    so notifications are keyed by user_id.
    Query param: admin_id (int, required) - this is the users.id of the admin.
    Uses a dedicated connection to avoid shared connection state issues.
    """
    admin_id = request.args.get('admin_id')
    if not admin_id:
        return jsonify({'error': 'admin_id is required'}), 400
    try:
        admin_id = int(admin_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'admin_id must be an integer'}), 400
    try:
        import psycopg as _psycopg
        from config import SUPABASE_DB_URL as _SUPABASE_DB_URL
        from psycopg.rows import dict_row as _dict_row
        _conn = _psycopg.connect(conninfo=_SUPABASE_DB_URL)
        try:
            _cur = _conn.cursor(row_factory=_dict_row)
            _cur.execute(
                """
                SELECT id, title, message, type, is_read, created_at
                FROM notifications
                WHERE user_id = %s AND type LIKE 'admin\\_%%'
                ORDER BY created_at DESC
                """,
                (admin_id,)
            )
            rows = _cur.fetchall()
            result = []
            for row in rows:
                entry = dict(row)
                if entry.get('created_at'):
                    entry['created_at'] = entry['created_at'].isoformat()
                result.append(entry)
            return jsonify(result), 200
        finally:
            _conn.close()
    except Exception as e:
        print(f"GET ADMIN NOTIFICATIONS ERROR: {e}")
        return jsonify({'error': str(e)}), 500



@app.route('/admin/notifications/read-all', methods=['POST'])
@app.route('/api/admin/notifications/read-all', methods=['POST'])
def mark_all_admin_notifications_read():
    """Mark all notifications as read for an admin.
    Request body: { "admin_id": int }
    Uses a dedicated connection to avoid shared connection state issues.
    """
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id')
    if admin_id is None:
        return jsonify({'error': 'admin_id is required'}), 400
    try:
        admin_id = int(admin_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'admin_id must be an integer'}), 400
    try:
        import psycopg as _psycopg
        from config import SUPABASE_DB_URL as _SUPABASE_DB_URL
        _conn = _psycopg.connect(conninfo=_SUPABASE_DB_URL)
        try:
            _cur = _conn.cursor()
            _cur.execute(
                "UPDATE notifications SET is_read = TRUE WHERE user_id = %s AND type LIKE 'admin_%%' AND is_read = FALSE",
                (admin_id,)
            )
            updated = _cur.rowcount
            _conn.commit()
            return jsonify({'updated': updated}), 200
        finally:
            _conn.close()
    except Exception as e:
        print(f"MARK ALL ADMIN NOTIFICATIONS READ ERROR: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/admin/notifications/<int:notif_id>/read', methods=['POST'])
@app.route('/api/admin/notifications/<int:notif_id>/read', methods=['POST'])
def mark_admin_notification_read(notif_id):
    """Mark a single admin notification as read.
    Request body: { "admin_id": int }
    Uses a dedicated connection to avoid shared connection state issues.
    """
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id')
    if admin_id is None:
        return jsonify({'error': 'admin_id is required'}), 400
    try:
        admin_id = int(admin_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'admin_id must be an integer'}), 400
    try:
        import psycopg as _psycopg
        from config import SUPABASE_DB_URL as _SUPABASE_DB_URL
        from psycopg.rows import dict_row as _dict_row
        _conn = _psycopg.connect(conninfo=_SUPABASE_DB_URL)
        try:
            _cur = _conn.cursor(row_factory=_dict_row)
            _cur.execute(
                "SELECT id, user_id, title, message, type, is_read, created_at FROM notifications WHERE id = %s",
                (notif_id,)
            )
            notif = _cur.fetchone()
            if not notif:
                return jsonify({'error': 'Notification not found'}), 404
            if notif['user_id'] != admin_id:
                return jsonify({'error': 'Forbidden'}), 403
            _cur.execute(
                "UPDATE notifications SET is_read = TRUE WHERE id = %s",
                (notif_id,)
            )
            _conn.commit()
            entry = dict(notif)
            entry['is_read'] = True
            if entry.get('created_at'):
                entry['created_at'] = entry['created_at'].isoformat()
            return jsonify(entry), 200
        finally:
            _conn.close()
    except Exception as e:
        print(f"MARK ADMIN NOTIFICATION READ ERROR: {e}")
        return jsonify({'error': str(e)}), 500


# ?????????????????????????????????????????????
# CHAT ENDPOINTS
# ?????????????????????????????????????????????

@app.route('/users/search', methods=['GET'])
@app.route('/api/users/search', methods=['GET'])
def users_search():
    """Search users by name or email. Used by admin chat to start new conversations."""
    q = (request.args.get('q') or '').strip()[:50]
    try:
        limit = max(1, min(int(request.args.get('limit', 10) or 10), 50))
    except (ValueError, TypeError):
        limit = 10
    if len(q) < 2:
        return jsonify([]), 200
    try:
        cur = get_cursor()
        cur.execute("""
            SELECT id, full_name, email, auth_provider FROM users
            WHERE (full_name ILIKE %s OR email ILIKE %s)
              AND COALESCE(auth_provider, '') != 'admin_walkin'
              AND (email NOT LIKE %s OR email IS NULL)
            ORDER BY full_name ASC
            LIMIT %s
        """, (f'%{q}%', f'%{q}%', '%@autoride.internal', limit))
        rows = cur.fetchall()
        return jsonify([dict(r) for r in rows]), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


def match_livechat_faq(msg_text):
    """Match message against database-driven chat_faqs table."""
    if not msg_text:
        return None
    try:
        cur = get_cursor()
        # Check if FAQ auto-reply is enabled
        cur.execute("SELECT value FROM settings WHERE key = 'chat_faq_autoreply_enabled' LIMIT 1")
        row = cur.fetchone()
        if row and str(row.get('value', '')).strip().lower() == 'false':
            cur.close()
            return None

        cur.execute("""
            SELECT id, chip_label, question, keywords, answer 
            FROM chat_faqs 
            WHERE is_active = TRUE 
            ORDER BY display_order ASC, id ASC
        """)
        faqs = cur.fetchall()
        cur.close()

        m = msg_text.lower().strip()
        for faq in faqs:
            keywords_raw = faq.get('keywords', '')
            keywords = [k.strip().lower() for k in keywords_raw.split(',') if k.strip()]
            if faq.get('question') and faq['question'].lower().strip() == m:
                return faq['answer']
            if any(k in m for k in keywords):
                return faq['answer']
    except Exception as e:
        print(f"[match_livechat_faq] Error: {e}")
    return None


# ==================== LIVE CHAT FAQ & AI ASSISTANT CONTROLS ====================

@app.route('/chat/config', methods=['GET'])
@app.route('/api/chat/config', methods=['GET'])
def get_chat_config():
    """Public endpoint for customer web & mobile apps to fetch chat settings and active FAQs."""
    try:
        cur = get_cursor()
        cur.execute("SELECT key, value FROM settings WHERE key IN ('chat_faq_enabled', 'chat_faq_autoreply_enabled', 'ai_assistant_enabled', 'ai_assistant_autoreply_enabled', 'ai_assistant_greeting', 'ai_assistant_fallback')")
        settings_rows = cur.fetchall()
        settings_map = {r['key']: r['value'] for r in settings_rows}

        cur.execute("""
            SELECT id, category, chip_label, question, keywords, answer, display_order
            FROM chat_faqs
            WHERE is_active = TRUE
            ORDER BY display_order ASC, id ASC
        """)
        faq_rows = cur.fetchall()
        cur.close()

        faq_enabled = str(settings_map.get('chat_faq_enabled', 'true')).strip().lower() != 'false'
        faq_autoreply = str(settings_map.get('chat_faq_autoreply_enabled', 'true')).strip().lower() != 'false'
        ai_enabled = str(settings_map.get('ai_assistant_enabled', 'true')).strip().lower() != 'false'
        ai_autoreply = str(settings_map.get('ai_assistant_autoreply_enabled', 'true')).strip().lower() != 'false'
        ai_greeting = settings_map.get('ai_assistant_greeting') or "Hello! 👋 I'm the Autoride assistant. Ask me about booking, pricing, requirements, payments, and more!"
        ai_fallback = settings_map.get('ai_assistant_fallback') or "I'm sorry, I didn't quite understand that. Please leave your message and our support team will get back to you!"

        faqs = [dict(f) for f in faq_rows]

        return jsonify({
            "faq_enabled": faq_enabled,
            "faq_autoreply_enabled": faq_autoreply,
            "ai_assistant_enabled": ai_enabled,
            "ai_assistant_autoreply_enabled": ai_autoreply,
            "ai_assistant_greeting": ai_greeting,
            "ai_assistant_fallback": ai_fallback,
            "faqs": faqs
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/chat/controls', methods=['GET'])
@app.route('/api/admin/chat/controls', methods=['GET'])
def get_admin_chat_controls():
    """Admin endpoint to fetch all chat/AI toggles and the full FAQ list (active & inactive)."""
    try:
        cur = get_cursor()
        cur.execute("SELECT key, value FROM settings WHERE key IN ('chat_faq_enabled', 'chat_faq_autoreply_enabled', 'ai_assistant_enabled', 'ai_assistant_autoreply_enabled', 'ai_assistant_greeting', 'ai_assistant_fallback')")
        settings_rows = cur.fetchall()
        settings_map = {r['key']: r['value'] for r in settings_rows}

        cur.execute("""
            SELECT id, category, chip_label, question, keywords, answer, display_order, is_active,
                   CAST(created_at AS TEXT) AS created_at, CAST(updated_at AS TEXT) AS updated_at
            FROM chat_faqs
            ORDER BY display_order ASC, id ASC
        """)
        faqs = [dict(f) for f in cur.fetchall()]
        cur.close()

        return jsonify({
            "settings": {
                "chat_faq_enabled": str(settings_map.get('chat_faq_enabled', 'true')).strip().lower() != 'false',
                "chat_faq_autoreply_enabled": str(settings_map.get('chat_faq_autoreply_enabled', 'true')).strip().lower() != 'false',
                "ai_assistant_enabled": str(settings_map.get('ai_assistant_enabled', 'true')).strip().lower() != 'false',
                "ai_assistant_autoreply_enabled": str(settings_map.get('ai_assistant_autoreply_enabled', 'true')).strip().lower() != 'false',
                "ai_assistant_greeting": settings_map.get('ai_assistant_greeting') or "Hello! 👋 I'm the Autoride assistant. Ask me about booking, pricing, requirements, payments, and more!",
                "ai_assistant_fallback": settings_map.get('ai_assistant_fallback') or "I'm sorry, I didn't quite understand that. Please leave your message and our support team will get back to you!"
            },
            "faqs": faqs
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/chat/controls', methods=['POST'])
@app.route('/api/admin/chat/controls', methods=['POST'])
def update_admin_chat_controls():
    """Admin endpoint to update chat & AI configuration settings."""
    try:
        data = request.get_json(silent=True) or {}
        cur = get_cursor()
        
        # Valid setting keys
        valid_keys = [
            'chat_faq_enabled',
            'chat_faq_autoreply_enabled',
            'ai_assistant_enabled',
            'ai_assistant_autoreply_enabled',
            'ai_assistant_greeting',
            'ai_assistant_fallback'
        ]

        for k in valid_keys:
            if k in data:
                val = data[k]
                if isinstance(val, bool):
                    val_str = 'true' if val else 'false'
                else:
                    val_str = str(val or '').strip()
                cur.execute("""
                    INSERT INTO settings (key, value)
                    VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, (k, val_str))

        commit_db()
        cur.close()
        return jsonify({"message": "Chat and AI controls updated successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/chat/faqs', methods=['POST'])
@app.route('/api/admin/chat/faqs', methods=['POST'])
def add_admin_chat_faq():
    """Admin endpoint to add a new Live Chat FAQ item."""
    try:
        data = request.get_json(silent=True) or {}
        chip_label = (data.get('chip_label') or '').strip()
        question = (data.get('question') or '').strip()
        keywords = (data.get('keywords') or '').strip()
        answer = (data.get('answer') or '').strip()
        category = (data.get('category') or 'general').strip()
        display_order = int(data.get('display_order', 0) or 0)
        is_active = bool(data.get('is_active', True))

        if not chip_label or not question or not answer:
            return jsonify({"error": "Chip label, Question, and Answer are required"}), 400

        cur = get_cursor()
        cur.execute("""
            INSERT INTO chat_faqs (category, chip_label, question, keywords, answer, display_order, is_active, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
            RETURNING id, category, chip_label, question, keywords, answer, display_order, is_active
        """, (category, chip_label, question, keywords, answer, display_order, is_active))
        new_faq = dict(cur.fetchone())
        commit_db()
        cur.close()
        return jsonify({"message": "FAQ created successfully", "faq": new_faq}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/chat/faqs/<int:faq_id>', methods=['PUT', 'POST'])
@app.route('/api/admin/chat/faqs/<int:faq_id>', methods=['PUT', 'POST'])
def update_admin_chat_faq(faq_id):
    """Admin endpoint to update an existing FAQ."""
    try:
        data = request.get_json(silent=True) or {}
        cur = get_cursor()
        cur.execute("SELECT * FROM chat_faqs WHERE id = %s", (faq_id,))
        existing = cur.fetchone()
        if not existing:
            cur.close()
            return jsonify({"error": "FAQ not found"}), 404

        chip_label = (data.get('chip_label') if 'chip_label' in data else existing['chip_label']) or ''
        question = (data.get('question') if 'question' in data else existing['question']) or ''
        keywords = (data.get('keywords') if 'keywords' in data else existing['keywords']) or ''
        answer = (data.get('answer') if 'answer' in data else existing['answer']) or ''
        category = (data.get('category') if 'category' in data else existing['category']) or 'general'
        display_order = int(data.get('display_order', existing['display_order']) or 0)
        is_active = bool(data.get('is_active', existing['is_active']))

        cur.execute("""
            UPDATE chat_faqs
            SET category = %s, chip_label = %s, question = %s, keywords = %s, answer = %s,
                display_order = %s, is_active = %s, updated_at = NOW()
            WHERE id = %s
            RETURNING id, category, chip_label, question, keywords, answer, display_order, is_active
        """, (category, chip_label.strip(), question.strip(), keywords.strip(), answer.strip(), display_order, is_active, faq_id))
        updated_faq = dict(cur.fetchone())
        commit_db()
        cur.close()
        return jsonify({"message": "FAQ updated successfully", "faq": updated_faq}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/chat/faqs/<int:faq_id>', methods=['DELETE'])
@app.route('/api/admin/chat/faqs/<int:faq_id>', methods=['DELETE'])
def delete_admin_chat_faq(faq_id):
    """Admin endpoint to delete an FAQ item."""
    try:
        cur = get_cursor()
        cur.execute("DELETE FROM chat_faqs WHERE id = %s RETURNING id", (faq_id,))
        deleted = cur.fetchone()
        if not deleted:
            cur.close()
            return jsonify({"error": "FAQ not found"}), 404
        commit_db()
        cur.close()
        return jsonify({"message": "FAQ deleted successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/chat/send', methods=['POST'])
@app.route('/api/chat/send', methods=['POST'])
def chat_send():
    """Send a chat message. Works for both user?admin and admin?user."""
    import psycopg as _psycopg
    from config import SUPABASE_DB_URL as _DB_URL
    from psycopg.rows import dict_row as _dict_row
    data = request.get_json(silent=True) or {}
    sender_type   = data.get('sender_type')    # 'user' or 'admin'
    sender_id     = data.get('sender_id')
    receiver_type = data.get('receiver_type')  # 'user' or 'admin'
    receiver_id   = data.get('receiver_id')
    message       = (data.get('message') or '').strip()
    if not all([sender_type, sender_id, receiver_type, receiver_id, message]):
        return jsonify({'error': 'Missing required fields'}), 400
    if len(message) > 250:
        return jsonify({'error': 'Message cannot exceed 250 characters'}), 400
    conn = None
    try:
        conn = _psycopg.connect(conninfo=_DB_URL)
        cur  = conn.cursor(row_factory=_dict_row)
        cur.execute("""
            INSERT INTO chat_messages (sender_type, sender_id, receiver_type, receiver_id, message)
            VALUES (%s, %s, %s, %s, %s) RETURNING id, created_at
        """, (sender_type, int(sender_id), receiver_type, int(receiver_id), message))
        row = cur.fetchone()
        conn.commit()

        # Auto-reply for Live Chat FAQs when customer asks Support
        if sender_type == 'user' and receiver_type == 'admin':
            try:
                faq_reply = match_livechat_faq(message)
                if faq_reply:
                    cur.execute("""
                        INSERT INTO chat_messages (sender_type, sender_id, receiver_type, receiver_id, message)
                        VALUES ('admin', %s, 'user', %s, %s)
                    """, (int(receiver_id), int(sender_id), faq_reply))
                    conn.commit()
            except Exception as _faq_err:
                print(f"[CHAT_FAQ] Auto-reply error: {_faq_err}")
        
        # Send push notification to receiver
        try:
            from notifications import fcm_service
            receiver_token = None
            sender_name = 'User'
            
            # Get receiver's FCM token and sender's name
            if receiver_type == 'admin':
                cur.execute("SELECT fcm_token, username FROM admins WHERE id = %s", (int(receiver_id),))
                receiver_row = cur.fetchone()
                if receiver_row:
                    receiver_token = receiver_row.get('fcm_token')
                # Get sender name (user)
                cur.execute("SELECT full_name FROM users WHERE id = %s", (int(sender_id),))
                sender_row = cur.fetchone()
                if sender_row:
                    sender_name = sender_row.get('full_name') or 'User'
            else:  # receiver is user
                cur.execute("SELECT fcm_token, full_name FROM users WHERE id = %s", (int(receiver_id),))
                receiver_row = cur.fetchone()
                if receiver_row:
                    receiver_token = receiver_row.get('fcm_token')
                # Get sender name (admin)
                cur.execute("SELECT username FROM admins WHERE id = %s", (int(sender_id),))
                sender_row = cur.fetchone()
                if sender_row:
                    sender_name = sender_row.get('username') or 'Support Team'
            
            # Send push notification if token exists
            if receiver_token:
                # Truncate message for notification
                notif_message = message[:100] + '...' if len(message) > 100 else message
                fcm_service.send_push(
                    receiver_token,
                    f'New message from {sender_name}',
                    notif_message
                )
        except Exception as notif_err:
            # Log but don't fail the request if notification fails
            print(f'Failed to send chat notification: {notif_err}')
        
        cur.close(); conn.close(); conn = None
        return jsonify({'id': row['id'], 'created_at': row['created_at'].isoformat()}), 201
    except Exception as e:
        if conn:
            try: conn.rollback()
            except: pass
            try: conn.close()
            except: pass
        return jsonify({'error': str(e)}), 500


@app.route('/chat/messages', methods=['GET'])
@app.route('/api/chat/messages', methods=['GET'])
def chat_messages():
    """Get conversation between a user and an admin (paginated, newest last)."""
    user_id  = request.args.get('user_id')
    admin_id = request.args.get('admin_id')
    try:
        limit = max(1, min(int(request.args.get('limit', 50) or 50), 100))
    except (ValueError, TypeError):
        limit = 50
    if not user_id or not admin_id:
        return jsonify({'error': 'user_id and admin_id required'}), 400
    try:
        user_id = int(user_id)
        admin_id = int(admin_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid user_id or admin_id format'}), 400
    try:
        cur = get_cursor()
        cur.execute("SET search_path = public")
        
        cur.execute("""
            SELECT id, sender_type, sender_id, receiver_type, receiver_id,
                   message, is_read, created_at
            FROM chat_messages
            WHERE (sender_type='user'  AND sender_id=%s AND receiver_type='admin')
               OR (sender_type='admin' AND receiver_type='user' AND receiver_id=%s)
            ORDER BY created_at ASC
            LIMIT %s
        """, (int(user_id), int(user_id), limit))
        rows = cur.fetchall()
        
        result = []
        for r in rows:
            d = dict(r)
            if d.get('created_at'): d['created_at'] = d['created_at'].isoformat()
            result.append(d)
        
        return jsonify(result), 200
    except Exception as e:
        print(f"[CHAT_MESSAGES] Error: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/chat-messages-raw', methods=['GET'])
@app.route('/api/debug/chat-messages-raw', methods=['GET'])
def debug_chat_messages_raw():
    """Debug: Show all chat messages in the database with full details."""
    try:
        cur = get_cursor()
        cur.execute("SET search_path = public")
        
        # Get all messages
        cur.execute("""
            SELECT id, sender_type, sender_id, receiver_type, receiver_id,
                   message, is_read, created_at
            FROM chat_messages
            ORDER BY created_at DESC
            LIMIT 50
        """)
        messages = [dict(r) for r in cur.fetchall()]
        for m in messages:
            if m.get('created_at'):
                m['created_at'] = m['created_at'].isoformat()
        
        # Get count
        cur.execute("SELECT COUNT(*) as cnt FROM chat_messages")
        total = cur.fetchone()['cnt']
        
        return jsonify({
            'total_messages': total,
            'recent_messages': messages
        }), 200
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/debug/chat-query-test', methods=['GET'])
@app.route('/api/debug/chat-query-test', methods=['GET'])
def debug_chat_query_test():
    """Debug: Test the exact query used by /chat/messages endpoint."""
    user_id = request.args.get('user_id', '33')  # Default to user 33 from screenshot
    admin_id = request.args.get('admin_id', '20')  # Default to admin 20 from screenshot
    
    try:
        cur = get_cursor()
        cur.execute("SET search_path = public")
        
        # Run the exact same query as /chat/messages
        cur.execute("""
            SELECT id, sender_type, sender_id, receiver_type, receiver_id,
                   message, is_read, created_at
            FROM chat_messages
            WHERE (sender_type='user'  AND sender_id=%s   AND receiver_type='admin' AND receiver_id=%s)
               OR (sender_type='admin' AND sender_id=%s   AND receiver_type='user'  AND receiver_id=%s)
            ORDER BY created_at ASC
            LIMIT 100
        """, (int(user_id), int(admin_id), int(admin_id), int(user_id)))
        
        messages = [dict(r) for r in cur.fetchall()]
        for m in messages:
            if m.get('created_at'):
                m['created_at'] = m['created_at'].isoformat()
        
        return jsonify({
            'query_params': {
                'user_id': int(user_id),
                'admin_id': int(admin_id)
            },
            'message_count': len(messages),
            'messages': messages
        }), 200
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/chat/inbox', methods=['GET'])
@app.route('/api/chat/inbox', methods=['GET'])
def chat_inbox():
    """
    Get inbox for an admin: list of users who have chatted, with last message and unread count.
    Or for a user: list of admins they've chatted with.
    """
    viewer_type = str(request.args.get('viewer_type') or '').strip().lower()
    viewer_id   = request.args.get('viewer_id')
    if not viewer_type or not viewer_id:
        return jsonify({'error': 'viewer_type and viewer_id required'}), 400
    if viewer_type not in ['admin', 'user', 'customer', 'driver', 'staff', 'system']:
        return jsonify({'error': 'Invalid viewer_type'}), 400
    try:
        viewer_id = int(viewer_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid viewer_id format'}), 400
    try:
        cur = get_cursor()
        if viewer_type == 'admin':
            # Get all unique users who have chatted with support team, with latest message
            cur.execute("""
                SELECT
                    other_id,
                    last_message,
                    last_at,
                    (SELECT COUNT(*) FROM chat_messages
                     WHERE receiver_type='admin'
                       AND sender_type='user' AND sender_id=sub.other_id
                       AND is_read=FALSE) AS unread_count
                FROM (
                    SELECT DISTINCT ON (other_id)
                        CASE
                            WHEN sender_type='user' THEN sender_id
                            ELSE receiver_id
                        END AS other_id,
                        message AS last_message,
                        created_at AS last_at
                    FROM chat_messages
                    WHERE sender_type='admin' OR receiver_type='admin'
                    ORDER BY other_id, created_at DESC
                ) sub
                ORDER BY last_at DESC
            """)
            rows = cur.fetchall()
            result = []
            for r in rows:
                d = dict(r)
                if d.get('last_at'): d['last_at'] = d['last_at'].isoformat()
                cur.execute("SELECT full_name, email FROM users WHERE id=%s", (d['other_id'],))
                u = cur.fetchone()
                d['other_name'] = u['full_name'] if u else 'Unknown'
                d['other_email'] = u['email'] if u else ''
                result.append(d)
        else:
            # Get all unique admins this user has chatted with, with latest message
            cur.execute("""
                SELECT
                    other_id,
                    last_message,
                    last_at,
                    (SELECT COUNT(*) FROM chat_messages
                     WHERE receiver_type='user' AND receiver_id=%s
                       AND sender_type='admin' AND sender_id=sub.other_id
                       AND is_read=FALSE) AS unread_count
                FROM (
                    SELECT DISTINCT ON (other_id)
                        CASE
                            WHEN sender_type='admin' THEN sender_id
                            ELSE receiver_id
                        END AS other_id,
                        message AS last_message,
                        created_at AS last_at
                    FROM chat_messages
                    WHERE (sender_type='user' AND sender_id=%s)
                       OR (receiver_type='user' AND receiver_id=%s)
                    ORDER BY other_id,
                        CASE
                            WHEN sender_type='admin' THEN sender_id
                            ELSE receiver_id
                        END,
                        created_at DESC
                ) sub
                ORDER BY last_at DESC
            """, (int(viewer_id), int(viewer_id), int(viewer_id)))
            rows = cur.fetchall()
            result = []
            for r in rows:
                d = dict(r)
                if d.get('last_at'): d['last_at'] = d['last_at'].isoformat()
                cur.execute("SELECT username FROM admins WHERE id=%s", (d['other_id'],))
                a = cur.fetchone()
                d['other_name'] = a['username'] if a else 'Admin'
                result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/chat/mark-read', methods=['POST'])
@app.route('/api/chat/mark-read', methods=['POST'])
def chat_mark_read():
    """Mark all messages in a conversation as read for the receiver."""
    data          = request.get_json(silent=True) or {}
    receiver_type = data.get('receiver_type')
    receiver_id   = data.get('receiver_id')
    sender_type   = data.get('sender_type')
    sender_id     = data.get('sender_id')
    if not all([receiver_type, receiver_id, sender_type, sender_id]):
        return jsonify({'error': 'Missing fields'}), 400
    allowed_chat_roles = ['admin', 'customer', 'driver', 'staff', 'user', 'system']
    receiver_type = str(receiver_type).strip().lower()
    sender_type = str(sender_type).strip().lower()
    if receiver_type not in allowed_chat_roles or sender_type not in allowed_chat_roles:
        return jsonify({'error': 'Invalid sender or receiver type'}), 400
    try:
        receiver_id = int(receiver_id)
        sender_id = int(sender_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid user ID format'}), 400
    try:
        cur = get_cursor()
        if receiver_type == 'admin' and sender_type == 'user':
            cur.execute("""
                UPDATE chat_messages SET is_read=TRUE
                WHERE receiver_type='admin'
                  AND sender_type='user' AND sender_id=%s
                  AND is_read=FALSE
            """, (int(sender_id),))
        elif receiver_type == 'user' and sender_type == 'admin':
            cur.execute("""
                UPDATE chat_messages SET is_read=TRUE
                WHERE receiver_type='user' AND receiver_id=%s
                  AND sender_type='admin'
                  AND is_read=FALSE
            """, (int(receiver_id),))
        else:
            cur.execute("""
                UPDATE chat_messages SET is_read=TRUE
                WHERE receiver_type=%s AND receiver_id=%s
                  AND sender_type=%s   AND sender_id=%s
                  AND is_read=FALSE
            """, (receiver_type, int(receiver_id), sender_type, int(sender_id)))
        commit_db()
        return jsonify({'message': 'Marked as read'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/chat/admins', methods=['GET'])
@app.route('/api/chat/admins', methods=['GET'])
def chat_list_admins():
    """Return list of active admins a customer can chat with.
    Falls back to all admins if is_active column doesn't exist yet.
    Also includes admins the user has already chatted with.
    """
    user_id = request.args.get('user_id')
    try:
        cur = get_cursor()
        # Check if is_active column exists
        cur.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name='admins' AND column_name='is_active'
        """)
        has_col = cur.fetchone()
        if has_col:
            cur.execute("""
                SELECT id, username FROM admins
                WHERE is_active IS TRUE OR is_active IS NULL
                ORDER BY id ASC
            """)
        else:
            cur.execute("SELECT id, username FROM admins ORDER BY id ASC")
        rows = cur.fetchall()
        result = [dict(r) for r in rows]

        # If no admins found via is_active, fall back to admins from existing conversations
        if not result and user_id:
            try:
                cur.execute("""
                    SELECT DISTINCT
                        CASE WHEN sender_type='admin' THEN sender_id ELSE receiver_id END AS id
                    FROM chat_messages
                    WHERE (sender_type='user' AND sender_id=%s)
                       OR (receiver_type='user' AND receiver_id=%s)
                """, (int(user_id), int(user_id)))
                admin_ids = [r['id'] for r in cur.fetchall()]
                if admin_ids:
                    cur.execute("SELECT id, username FROM admins WHERE id = ANY(%s) ORDER BY id ASC", (admin_ids,))
                    result = [dict(r) for r in cur.fetchall()]
            except Exception:
                pass

        # Last resort: return first admin
        if not result:
            cur.execute("SELECT id, username FROM admins ORDER BY id ASC LIMIT 1")
            row = cur.fetchone()
            if row:
                result = [dict(row)]

        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


# ── ADD-ONS CRUD ENDPOINTS ──
@app.route('/addons', methods=['GET'])
@app.route('/api/addons', methods=['GET'])
def get_addons():
    """Fetch all available rental addons from database."""
    try:
        cur = get_cursor()
        cur.execute("SELECT id, name, price_per_day, description FROM addons ORDER BY name ASC")
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d['price_per_day'] = float(d['price_per_day'])
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/addons', methods=['POST'])
@app.route('/api/addons', methods=['POST'])
def create_addon():
    """Create a new rental addon. Admin only validation."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name', '') or '').strip()[:50]
    price = data.get('price_per_day')
    desc = (data.get('description', '') or '').strip()[:250]
    admin_id = data.get('admin_id')

    if not name or price is None or not admin_id:
        return jsonify({'error': 'Name, price per day, and admin_id are required.'}), 400

    try:
        price_val = max(0.0, min(10000.0, float(price)))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid price per day.'}), 400

    try:
        cur = get_cursor()
        if not check_staff_permission(admin_id, 'perm_addons'):
            return jsonify({'error': 'Unauthorized. Add-ons management permission required.'}), 403

        cur.execute("""
            INSERT INTO addons (name, price_per_day, description)
            VALUES (%s, %s, %s) RETURNING id
        """, (name, price_val, desc))
        addon_id = cur.fetchone()['id']
        commit_db()
        return jsonify({'message': 'Addon created successfully', 'id': addon_id}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/addons/<int:addon_id>', methods=['GET'])
@app.route('/api/addons/<int:addon_id>', methods=['GET'])
def get_single_addon(addon_id):
    """Fetch single addon details."""
    try:
        cur = get_cursor()
        cur.execute("SELECT id, name, price_per_day, description, is_active FROM addons WHERE id = %s", (addon_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'Addon not found'}), 404
        return jsonify({'id': row['id'], 'name': row['name'], 'price_per_day': float(row['price_per_day']), 'description': row['description'], 'is_active': bool(row['is_active'])}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/addons/<int:addon_id>', methods=['PUT'])
@app.route('/api/addons/<int:addon_id>', methods=['PUT'])
def update_addon(addon_id):
    """Update an existing addon. Admin only validation."""
    data = request.get_json(silent=True) or {}
    name = str(data.get('name', '') or '').strip()[:100]
    price = data.get('price_per_day')
    desc = str(data.get('description', '') or '').strip()[:250]
    if price is not None:
        try:
            price = max(0.0, min(100000.0, float(price)))
        except (ValueError, TypeError):
            return jsonify({'error': 'Invalid price per day'}), 400
    admin_id = data.get('admin_id')

    if not admin_id:
        return jsonify({'error': 'admin_id is required.'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id FROM users WHERE id = %s AND role = 'super_admin'", (admin_id,))

        if not cur.fetchone():
            return jsonify({'error': 'Unauthorized. Only Super Admin can manage add-ons.'}), 403

        updates = []
        params = []
        if name:
            updates.append("name = %s")
            params.append(name)
        if price is not None:
            updates.append("price_per_day = %s")
            params.append(float(price))
        if desc is not None:
            updates.append("description = %s")
            params.append(desc)

        if not updates:
            return jsonify({'error': 'No fields to update.'}), 400

        params.append(addon_id)
        cur.execute(f"UPDATE addons SET {', '.join(updates)} WHERE id = %s", tuple(params))
        commit_db()
        return jsonify({'message': 'Addon updated successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/addons/<int:addon_id>', methods=['DELETE'])
@app.route('/api/addons/<int:addon_id>', methods=['DELETE'])
def delete_addon(addon_id):
    """Delete an addon. Admin only validation."""
    # Handle optional JSON or Query string arguments
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id') or request.args.get('admin_id')

    if not admin_id:
        return jsonify({'error': 'admin_id is required.'}), 400

    try:
        cur = get_cursor()
        if not check_staff_permission(admin_id, 'perm_addons'):
            return jsonify({'error': 'Unauthorized. Add-ons management permission required.'}), 403

        cur.execute("DELETE FROM addons WHERE id = %s", (addon_id,))
        commit_db()
        return jsonify({'message': 'Addon deleted successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


# ── INSURANCE OPTIONS CRUD ENDPOINTS ──
@app.route('/insurance-options', methods=['GET'])
@app.route('/api/insurance-options', methods=['GET'])
def get_insurance_options():
    """Fetch all available insurance packages from database."""
    try:
        cur = get_cursor()
        include_inactive = request.args.get('all', 'false').lower() == 'true'
        if include_inactive:
            cur.execute("SELECT id, name, price_per_day, description, is_active FROM insurance_options ORDER BY price_per_day ASC")
        else:
            cur.execute("SELECT id, name, price_per_day, description, is_active FROM insurance_options WHERE is_active = TRUE ORDER BY price_per_day ASC")
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d['price_per_day'] = float(d['price_per_day'])
            d['is_active'] = bool(d.get('is_active', True))
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/insurance-options', methods=['POST'])
@app.route('/api/insurance-options', methods=['POST'])
def create_insurance_option():
    """Create a new insurance package. Super Admin / Admin validation."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name', '') or '').strip()[:50]
    price = data.get('price_per_day')
    desc = (data.get('description', '') or '').strip()[:250]
    admin_id = data.get('admin_id')

    if not name or price is None or not admin_id:
        return jsonify({'error': 'Name, price per day, and admin_id are required.'}), 400

    try:
        price_val = max(0.0, min(20000.0, float(price)))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid price per day.'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, role FROM users WHERE id = %s", (admin_id,))
        user = cur.fetchone()
        if not user or user.get('role', '').lower().replace(' ', '_') not in ('super_admin', 'superadmin', 'admin'):
            return jsonify({'error': 'Unauthorized. Admin privileges required.'}), 403

        cur.execute("""
            INSERT INTO insurance_options (name, price_per_day, description, is_active)
            VALUES (%s, %s, %s, TRUE) RETURNING id
        """, (name, price_val, desc))
        ins_id = cur.fetchone()['id']
        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=user['full_name'],
            action='CREATE_INSURANCE_PACKAGE',
            target_type='INSURANCE',
            target_id=str(ins_id),
            details=f"Created insurance package: {name} (₱{float(price):,.2f}/day)"
        )
        return jsonify({'message': 'Insurance package created successfully', 'id': ins_id}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/insurance-options/<int:ins_id>', methods=['GET'])
@app.route('/api/insurance-options/<int:ins_id>', methods=['GET'])
def get_single_insurance_option(ins_id):
    """Fetch single insurance package detail."""
    try:
        cur = get_cursor()
        cur.execute("SELECT id, name, price_per_day, description, is_active FROM insurance_options WHERE id = %s", (ins_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'Insurance package not found'}), 404
        return jsonify({
            'id': row['id'],
            'name': row['name'],
            'price_per_day': float(row['price_per_day']),
            'description': row['description'],
            'is_active': bool(row['is_active'])
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/insurance-options/<int:ins_id>', methods=['PUT'])
@app.route('/api/insurance-options/<int:ins_id>', methods=['PUT'])
def update_insurance_option(ins_id):
    """Update an insurance package."""
    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip() if data.get('name') is not None else None
    price = data.get('price_per_day')
    desc = data.get('description', '').strip() if data.get('description') is not None else None
    is_active = data.get('is_active')
    admin_id = data.get('admin_id')

    if not admin_id:
        return jsonify({'error': 'admin_id is required.'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, role FROM users WHERE id = %s", (admin_id,))
        user = cur.fetchone()
        if not user or user.get('role', '').lower().replace(' ', '_') not in ('super_admin', 'superadmin', 'admin'):
            return jsonify({'error': 'Unauthorized. Admin privileges required.'}), 403

        updates = []
        params = []
        if name:
            updates.append("name = %s")
            params.append(name)
        if price is not None:
            updates.append("price_per_day = %s")
            params.append(float(price))
        if desc is not None:
            updates.append("description = %s")
            params.append(desc)
        if is_active is not None:
            updates.append("is_active = %s")
            params.append(bool(is_active))

        if not updates:
            return jsonify({'error': 'No fields to update.'}), 400

        updates.append("updated_at = NOW()")
        params.append(ins_id)
        cur.execute(f"UPDATE insurance_options SET {', '.join(updates)} WHERE id = %s", tuple(params))
        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=user['full_name'],
            action='UPDATE_INSURANCE_PACKAGE',
            target_type='INSURANCE',
            target_id=str(ins_id),
            details=f"Updated insurance package ID: {ins_id}"
        )
        return jsonify({'message': 'Insurance package updated successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/insurance-options/<int:ins_id>', methods=['DELETE'])
@app.route('/api/insurance-options/<int:ins_id>', methods=['DELETE'])
def delete_insurance_option(ins_id):
    """Delete an insurance package."""
    data = request.get_json(silent=True) or {}
    admin_id = data.get('admin_id') or request.args.get('admin_id')

    if not admin_id:
        return jsonify({'error': 'admin_id is required.'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, role FROM users WHERE id = %s", (admin_id,))
        user = cur.fetchone()
        if not user or user.get('role', '').lower().replace(' ', '_') not in ('super_admin', 'superadmin', 'admin'):
            return jsonify({'error': 'Unauthorized. Admin privileges required.'}), 403

        cur.execute("SELECT name FROM insurance_options WHERE id = %s", (ins_id,))
        existing = cur.fetchone()

        cur.execute("DELETE FROM insurance_options WHERE id = %s", (ins_id,))
        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=user['full_name'],
            action='DELETE_INSURANCE_PACKAGE',
            target_type='INSURANCE',
            target_id=str(ins_id),
            details=f"Deleted insurance package: {existing['name'] if existing else ins_id}"
        )
        return jsonify({'message': 'Insurance package deleted successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/expenses', methods=['POST'])
@app.route('/api/admin/expenses', methods=['POST'])
def record_expense():
    """Record a new vehicle expense. Accessible by admins and staff."""
    vehicle_id = request.form.get('vehicle_id')
    expense_type = request.form.get('expense_type')
    amount = request.form.get('amount')
    expense_date = request.form.get('expense_date')
    description = request.form.get('description', '')
    recorded_by = request.form.get('recorded_by')

    if not vehicle_id or not expense_type or not amount or not expense_date or not recorded_by:
        return jsonify({'error': 'Vehicle, type, amount, date, and recorded_by are required.'}), 400

    proof_image_url = None
    if 'proof_image' in request.files:
        file = request.files['proof_image']
        if file.filename != '':
            _img_err = reject_non_image(file, "Expense receipt", allow_pdf=True)
            if _img_err:
                return _img_err
            ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else 'jpg'
            filename = f"expense_{recorded_by}_{int(datetime.now().timestamp())}.{ext}"
            file_data = file.read()
            try:
                supabase.storage.from_('uploads').upload(
                    path=filename,
                    file=file_data,
                    file_options={"content-type": f"image/{ext}", "upsert": "true"}
                )
                proof_image_url = supabase.storage.from_('uploads').get_public_url(filename)
            except Exception as e:
                print(f"[record_expense] Supabase storage upload failed: {e}")
                return jsonify({'error': 'Failed to upload receipt image. Please try again.'}), 500

    try:
        cur = get_cursor()
        
        # Verify requester exists and is an admin/staff
        cur.execute("SELECT role FROM users WHERE id = %s", (recorded_by,))
        user_row = cur.fetchone()
        if not user_row or user_row['role'] not in ['admin', 'super_admin', 'superadmin', 'staff']:
            return jsonify({'error': 'Unauthorized. Only admin staff can record expenses.'}), 403

        cur.execute("""
            INSERT INTO vehicle_expenses (vehicle_id, expense_type, amount, expense_date, description, proof_image_url, recorded_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (int(vehicle_id), expense_type, float(amount), expense_date, description, proof_image_url, int(recorded_by)))
        
        expense_id = cur.fetchone()['id']
        commit_db()
        return jsonify({'message': 'Expense recorded successfully', 'id': expense_id}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/expenses', methods=['GET'])
@app.route('/api/admin/expenses', methods=['GET'])
def get_expenses():
    """Retrieve filtered list of expenses."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    admin_id = request.args.get('admin_id')
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None

    vehicle_id = request.args.get('vehicle_id')
    try:
        vehicle_id = int(vehicle_id) if vehicle_id else None
    except (ValueError, TypeError):
        vehicle_id = None

    date_from = str(request.args.get('date_from') or '').strip()[:10] or None
    date_to = str(request.args.get('date_to') or '').strip()[:10] or None

    try:
        cur = get_cursor()
        
        # Determine location lock if any
        location_filter = None
        if admin_id:
            cur.execute("SELECT role, assigned_location FROM users WHERE id = %s", (admin_id,))
            adm = cur.fetchone()
            if adm and adm['role'] == 'admin' and adm['assigned_location']:
                location_filter = adm['assigned_location']

        query = """
            SELECT e.*, v.brand, v.model, v.plate_number, u.full_name as recorder_name
            FROM vehicle_expenses e
            JOIN vehicles v ON e.vehicle_id = v.id
            LEFT JOIN users u ON e.recorded_by = u.id
            WHERE 1=1
        """
        params = []
        if location_filter:
            query += " AND v.location = %s"
            params.append(location_filter)
        if date_from:
            query += " AND e.expense_date >= %s"
            params.append(date_from)
        if date_to:
            query += " AND e.expense_date <= %s"
            params.append(date_to)
        if vehicle_id and vehicle_id != 'all':
            query += " AND e.vehicle_id = %s"
            params.append(int(vehicle_id))

        query += " ORDER BY e.expense_date DESC"
        cur.execute(query, tuple(params))
        rows = cur.fetchall()

        expenses_list = []
        for r in rows:
            expenses_list.append({
                "id": r['id'],
                "vehicle_id": r['vehicle_id'],
                "brand": r['brand'],
                "model": r['model'],
                "plate_number": r['plate_number'],
                "expense_type": r['expense_type'],
                "amount": float(r['amount']),
                "expense_date": r['expense_date'].strftime('%Y-%m-%d'),
                "description": r['description'],
                "proof_image_url": r['proof_image_url'],
                "recorder_name": r['recorder_name'] or 'Unknown Admin',
                "recorded_by": r['recorded_by']
            })

        return jsonify(expenses_list), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/expenses/<int:expense_id>', methods=['DELETE'])
@app.route('/api/admin/expenses/<int:expense_id>', methods=['DELETE'])
def delete_expense(expense_id):
    """Delete an expense record. Super Admin only validation."""
    admin_id = request.args.get('admin_id')
    if not admin_id:
        return jsonify({'error': 'admin_id is required.'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (admin_id,))
        user_row = cur.fetchone()
        if not user_row or user_row['role'] not in ['super_admin', 'superadmin']:
            return jsonify({'error': 'Unauthorized. Only Super Admin can delete expense records.'}), 403

        cur.execute("DELETE FROM vehicle_expenses WHERE id = %s", (expense_id,))
        commit_db()
        return jsonify({'message': 'Expense record deleted successfully'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

# ==================== BLACKOUT DATES ====================
@app.route('/public/blackout-dates', methods=['GET'])
@app.route('/api/public/blackout-dates', methods=['GET'])
def get_public_blackout_dates():
    start_date = request.args.get('start')
    end_date = request.args.get('end')
    try:
        cur = get_cursor()
        query = "SELECT start_date, end_date, reason, affected_vehicles FROM blackout_dates"
        params = []
        if start_date and end_date:
            query += " WHERE start_date <= %s AND end_date >= %s"
            params = [end_date, start_date]
        cur.execute(query, params)
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d['start_date'] = str(d['start_date'])
            d['end_date'] = str(d['end_date'])
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/blackout-dates', methods=['GET'])
@app.route('/api/admin/blackout-dates', methods=['GET'])
def get_admin_blackout_dates():
    try:
        cur = get_cursor()
        cur.execute("SELECT * FROM blackout_dates ORDER BY start_date DESC")
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d['start_date'] = str(d['start_date'])
            d['end_date'] = str(d['end_date'])
            d['created_at'] = str(d['created_at'])
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/blackout-dates', methods=['POST'])
@app.route('/api/admin/blackout-dates', methods=['POST'])
def add_admin_blackout_date():

    data = request.json or {}
    start_date = data.get('start_date')
    end_date = data.get('end_date')
    reason = data.get('reason')
    affected_vehicles = data.get('affected_vehicles', 'all')
    created_by = data.get('admin_id')
    
    if not all([start_date, end_date, reason, created_by]):
        return jsonify({'error': 'Missing required fields'}), 400

    try:
        from datetime import datetime as _dt
        d1 = _dt.strptime(str(start_date).strip(), '%Y-%m-%d')
        d2 = _dt.strptime(str(end_date).strip(), '%Y-%m-%d')
        if d1 > d2:
            return jsonify({'error': 'Start date cannot be after end date'}), 400
        if d1.year < 2020 or d2.year > 2099:
            return jsonify({'error': 'Dates must be between 2020 and 2099'}), 400
    except ValueError:
        return jsonify({'error': 'Dates must be in valid YYYY-MM-DD format'}), 400

    reason = str(reason).strip()[:100]
    affected_vehicles = str(affected_vehicles).strip()[:100]

    try:
        created_by = int(created_by)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid created_by admin_id'}), 400

    if not check_staff_permission(created_by, 'perm_blackout_dates'):
        return jsonify({'error': 'Unauthorized. Blackout dates management permission required.'}), 403
        
    try:
        cur = get_cursor()
        cur.execute(
            "INSERT INTO blackout_dates (start_date, end_date, reason, affected_vehicles, created_by) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (start_date, end_date, reason, affected_vehicles, created_by)
        )
        new_id = cur.fetchone()['id']
        commit_db()

        try:
            admin_name = 'Admin'
            if created_by:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (created_by,))
                u_row = cur.fetchone()
                if u_row: admin_name = u_row['full_name']
            log_activity(
                admin_id=created_by or 1,
                admin_name=admin_name,
                action='ADD_FLEET_BLACKOUT',
                target_type='FLEET_CALENDAR',
                target_id=new_id,
                details=f"Blocked fleet dates {start_date} to {end_date} (Vehicles: {affected_vehicles}). Reason: {reason}"
            )
        except Exception as _log_e:
            print(f"[LOG_ERR] add_admin_blackout_date: {_log_e}")

        return jsonify({'message': 'Blackout date added', 'id': new_id}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/blackout-dates/<int:b_id>', methods=['DELETE'])
@app.route('/api/admin/blackout-dates/<int:b_id>', methods=['DELETE'])
def delete_admin_blackout_date(b_id):
    data = request.get_json(silent=True) or {}
    requester_id = data.get('admin_id') or request.args.get('admin_id')
    try:
        cur = get_cursor()
        cur.execute("SELECT start_date, end_date, reason, affected_vehicles FROM blackout_dates WHERE id = %s", (b_id,))
        bo_row = cur.fetchone() or {}
        bo_info = f"{bo_row.get('start_date')} to {bo_row.get('end_date')} (Reason: {bo_row.get('reason') or 'N/A'})"

        cur.execute("DELETE FROM blackout_dates WHERE id = %s", (b_id,))
        commit_db()

        try:
            admin_name = 'Admin'
            if requester_id:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (requester_id,))
                u_row = cur.fetchone()
                if u_row: admin_name = u_row['full_name']
            log_activity(
                admin_id=requester_id or 1,
                admin_name=admin_name,
                action='DELETE_FLEET_BLACKOUT',
                target_type='FLEET_CALENDAR',
                target_id=b_id,
                details=f"Removed blackout period #{b_id}: {bo_info}"
            )
        except Exception as _log_e:
            print(f"[LOG_ERR] delete_admin_blackout_date: {_log_e}")

        return jsonify({'message': 'Blackout date deleted'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

# ==================== BLOCKED DATES HELPER ====================
@app.route('/vehicles/<int:vehicle_id>/blocked-dates', methods=['GET'])
@app.route('/api/vehicles/<int:vehicle_id>/blocked-dates', methods=['GET'])
def get_blocked_dates(vehicle_id):
    try:
        cur = get_cursor()
        # Active bookings for this vehicle
        cur.execute("""
            SELECT id, start_date, end_date FROM bookings
            WHERE vehicle_id = %s AND status IN ('Pending', 'Confirmed', 'Approved', 'Picked Up', 'Ongoing')
        """, (vehicle_id,))
        bookings = cur.fetchall()
        
        # Blackout dates — match 'all', NULL (legacy), or vehicle_id in comma-separated list
        vid_str = str(vehicle_id)
        cur.execute("""
            SELECT start_date, end_date FROM blackout_dates
            WHERE affected_vehicles IS NULL
               OR affected_vehicles = 'all'
               OR affected_vehicles = %s
               OR affected_vehicles LIKE %s
               OR affected_vehicles LIKE %s
               OR affected_vehicles LIKE %s
        """, (
            vid_str,                         # exact match (only vehicle)
            vid_str + ',%',                  # first in list: "1,2,3"
            '%,' + vid_str,                  # last in list: "2,3,1"
            '%,' + vid_str + ',%'            # middle in list: "2,1,3"
        ))
        blackouts = cur.fetchall()
        
        result = []
        for b in bookings:
            result.append({'id': b['id'], 'start_date': str(b['start_date']), 'end_date': str(b['end_date']), 'type': 'booking'})
        for b in blackouts:
            result.append({'start_date': str(b['start_date']), 'end_date': str(b['end_date']), 'type': 'blackout'})
            
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/fleet-bookings', methods=['GET'])
@app.route('/api/admin/fleet-bookings', methods=['GET'])
def get_fleet_bookings():
    start = request.args.get('start')
    end = request.args.get('end')
    is_all = request.args.get('all') == 'true' or not (start and end)
    status_filter = request.args.get('status')
    vehicle_id = request.args.get('vehicle_id')
    try:
        cur = get_cursor()
        try:
            cur.execute("""
                ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
                ALTER TABLE bookings ADD COLUMN IF NOT EXISTS dispatch_note TEXT DEFAULT 'N/A';
                ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
            """)
            commit_db()
        except Exception:
            rollback_db()
        query = """
            SELECT 
                b.id, b.vehicle_id, b.user_id,
                b.start_date, b.end_date, b.start_time, b.end_time,
                b.status, b.rental_type, b.pickup_location, b.service_type,
                b.base_price, b.total_price, b.amount_paid, b.balance_amount,
                b.payment_type, b.payment_status,
                COALESCE(b.payment_fee, 0.00) AS payment_fee,
                COALESCE(b.payment_fee_percent, 0.00) AS payment_fee_percent,
                COALESCE(b.payment_method, 'Cash') AS payment_method,
                COALESCE(b.driver_fee, 0.00) AS driver_fee,
                COALESCE(b.calendar_color, '') AS calendar_color,
                COALESCE(b.destination, '') AS destination,
                COALESCE(NULLIF(TRIM(b.dispatch_note), ''), 'N/A') AS dispatch_note,
        COALESCE(NULLIF(TRIM(b.social_media_platform), ''), NULLIF(TRIM(u.social_media_platform), ''), '') AS social_media_platform,
        COALESCE(NULLIF(TRIM(b.social_media_account), ''), NULLIF(TRIM(u.social_media_account), ''), '') AS social_media_account,
        COALESCE(NULLIF(TRIM(b.social_media_link), ''), NULLIF(TRIM(u.social_media_link), ''), '') AS social_media_link,
                COALESCE(b.rental_purpose, '') AS rental_purpose,
                b.merged_into_id,
                b.pre_merge_snapshot,
                v.brand, v.model, v.plate_number, v.vehicle_type, v.transmission, v.fuel_type, v.seats,
                v.daily_rate, v.status AS vehicle_status, v.location AS vehicle_location, v.vehicle_image,
                COALESCE(NULLIF(TRIM(u.full_name), ''), NULLIF(TRIM(b.customer_name), ''), 'Customer') AS customer_name,
                COALESCE(NULLIF(TRIM(u.phone), ''), NULLIF(TRIM(b.customer_phone), ''), 'N/A') AS customer_phone,
                COALESCE(u.email, '') AS customer_email,
                COALESCE(NULLIF(TRIM(b.customer_address), ''), NULLIF(TRIM(ld.address), ''), NULLIF(TRIM(ld.issuing_country_state), ''), NULLIF(TRIM(CONCAT_WS(', ', NULLIF(u.barangay, ''), NULLIF(u.municipality, ''), NULLIF(u.province, ''))), ''), 'N/A') AS customer_address,
                COALESCE(NULLIF(TRIM(ld.emergency_contact_name), ''), NULLIF(TRIM(b.emergency_name), ''), '') AS emergency_contact_name,
                COALESCE(NULLIF(TRIM(ld.emergency_contact_phone), ''), NULLIF(TRIM(b.emergency_phone), ''), '') AS emergency_contact_phone,
                COALESCE(NULLIF(TRIM(ld.emergency_contact_relationship), ''), NULLIF(TRIM(b.emergency_rel), ''), '') AS emergency_contact_relationship
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN license_details ld ON u.id = ld.user_id
            WHERE 1=1
        """
        params = []
        if not is_all and start and end:
            query += " AND b.start_date <= %s AND b.end_date >= %s"
            params.extend([end, start])
        
        if status_filter and status_filter.lower() in ('active', 'active_confirmed'):
            query += " AND LOWER(b.status) IN ('pending', 'confirmed', 'approved', 'picked up', 'ongoing', 'completed')"
        elif status_filter and status_filter.lower() not in ('all', ''):
            query += " AND LOWER(b.status) = %s"
            params.append(status_filter.lower())
        else:
            if not is_all:
                query += " AND LOWER(b.status) IN ('pending', 'confirmed', 'approved', 'picked up', 'ongoing', 'completed')"
            else:
                query += " AND LOWER(b.status) != 'deleted'"

        if vehicle_id and vehicle_id.lower() != 'all':
            query += " AND b.vehicle_id = %s"
            params.append(vehicle_id)

        query += " ORDER BY b.start_date ASC"
        try:
            cur.execute(query, tuple(params))
            rows = cur.fetchall()
        except Exception as q_err:
            if 'social_media_link' in str(q_err).lower():
                rollback_db()
                try:
                    cur.execute("""
                        ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
                    """)
                    commit_db()
                    cur.execute(query, tuple(params))
                    rows = cur.fetchall()
                except Exception:
                    rollback_db()
                    fallback_query = query.replace("COALESCE(NULLIF(TRIM(b.social_media_link), ''), NULLIF(TRIM(u.social_media_link), ''), '') AS social_media_link,", "'' AS social_media_link,")
                    cur.execute(fallback_query, tuple(params))
                    rows = cur.fetchall()
            else:
                raise q_err
        
        result = []
        for r in rows:
            d = dict(r)
            d['start_date'] = str(d['start_date'])
            d['end_date'] = str(d['end_date'])
            d['total_price'] = float(d['total_price'] or 0)
            d['amount_paid'] = float(d['amount_paid'] or 0)
            d['balance_amount'] = float(d['balance_amount'] or 0)
            d['payment_fee'] = float(d['payment_fee'] or 0)
            d['payment_fee_percent'] = float(d['payment_fee_percent'] or 0)
            d['daily_rate'] = float(d['daily_rate'] or 0)
            d['driver_fee'] = float(d.get('driver_fee') or 0)
            d['calendar_color'] = str(d.get('calendar_color') or '').strip()
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/fleet-bookings/upcoming-summary', methods=['GET'])
@app.route('/api/admin/fleet-bookings/upcoming-summary', methods=['GET'])
def get_upcoming_fleet_bookings_summary():
    """Lightweight booking span summary for future lookahead badges on the Fleet Calendar."""
    from datetime import datetime, timedelta
    start = request.args.get('start')
    end = request.args.get('end')
    try:
        if not start or not end:
            today_dt = datetime.utcnow().date()
            start_month_total = (today_dt.year * 12 + (today_dt.month - 1)) + 2
            s_year, s_month0 = divmod(start_month_total, 12)
            end_month_total = (today_dt.year * 12 + (today_dt.month - 1)) + 13
            e_year, e_month0 = divmod(end_month_total, 12)
            if not start:
                start = f"{s_year:04d}-{s_month0 + 1:02d}-01"
            if not end:
                # Next month start minus 1 day gives exact end of target month
                next_y, next_m0 = divmod(e_year * 12 + e_month0 + 1, 12)
                last_day_dt = datetime(next_y, next_m0 + 1, 1).date() - timedelta(days=1)
                end = last_day_dt.strftime('%Y-%m-%d')

        cur = get_cursor()
        cur.execute("""
            SELECT
                b.id, b.vehicle_id, b.start_date, b.end_date, b.status,
                COALESCE(b.balance_amount, 0.00) AS balance_amount,
                COALESCE(NULLIF(TRIM(u.full_name), ''), NULLIF(TRIM(b.customer_name), ''), '') AS customer_name
            FROM bookings b
            LEFT JOIN users u ON b.user_id = u.id
            WHERE b.start_date <= %s AND b.end_date >= %s
              AND LOWER(COALESCE(b.status, '')) NOT IN ('cancelled', 'rejected', 'deleted')
            ORDER BY b.start_date ASC
        """, (end, start))
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            result.append({
                'id': d.get('id'),
                'vehicle_id': d.get('vehicle_id'),
                'start_date': str(d.get('start_date') or ''),
                'end_date': str(d.get('end_date') or ''),
                'status': str(d.get('status') or ''),
                'balance_amount': float(d.get('balance_amount') or 0),
                'customer_name': str(d.get('customer_name') or '')
            })
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/fleet-calendar/activity-logs', methods=['GET'])
@app.route('/api/admin/fleet-calendar/activity-logs', methods=['GET'])
def get_fleet_calendar_activity_logs():
    """Returns audit history of all changes made on Fleet Calendar with admin identity."""
    try:
        cur = get_cursor()
        try:
            page = max(1, int(request.args.get('page', 1) or 1))
        except (ValueError, TypeError):
            page = 1
        try:
            limit = max(1, min(100, int(request.args.get('limit', 50) or 50)))
        except (ValueError, TypeError):
            limit = 50
        search_query = (request.args.get('q') or request.args.get('search') or '').strip().lower()[:50]

        where_clauses = [
            "(target_type = 'FLEET_CALENDAR' OR action IN ('UPDATE_FLEET_PRICING', 'UPDATE_BOOKING_PRICING', 'UPDATE_VEHICLE_RATE', 'IMPORT_FLEET_BOOKINGS_EXCEL', 'ADD_FLEET_BLACKOUT', 'DELETE_FLEET_BLACKOUT'))"
        ]
        params = []

        if search_query:
            where_clauses.append("(LOWER(admin_name) LIKE %s OR LOWER(action) LIKE %s OR LOWER(COALESCE(details, '')) LIKE %s)")
            params.extend([f"%{search_query}%", f"%{search_query}%", f"%{search_query}%"])

        where_sql = f"WHERE {' AND '.join(where_clauses)}"

        cur.execute(f"SELECT COUNT(*) as total FROM activity_logs {where_sql}", tuple(params))
        total = cur.fetchone()['total']

        offset = (page - 1) * limit
        cur.execute(f"SELECT * FROM activity_logs {where_sql} ORDER BY created_at DESC LIMIT %s OFFSET %s", tuple(params + [limit, offset]))
        logs = cur.fetchall()

        return jsonify({
            "logs": logs,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": max(1, (total + limit - 1) // limit)
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/fleet-calendar/export-excel', methods=['GET'])
@app.route('/api/admin/fleet-calendar/export-excel', methods=['GET'])
def export_fleet_calendar_excel():
    start = request.args.get('start')
    end = request.args.get('end')
    is_all = request.args.get('all') == 'true' or not (start and end)
    status_filter = request.args.get('status')
    vehicle_id = request.args.get('vehicle_id')
    try:
        cur = get_cursor()
        
        # 1. Fetch all active vehicles for the left column
        cur.execute("SELECT id, brand, model, plate_number, status FROM vehicles ORDER BY id ASC")
        v_rows = cur.fetchall()
        vehicles = [dict(v) for v in v_rows]
        
        # 2. Fetch bookings matching filter
        query = """
            SELECT 
                b.id, b.vehicle_id, b.user_id,
                b.start_date, b.end_date, b.start_time, b.end_time,
                b.status, b.rental_type, b.pickup_location, b.service_type,
                b.base_price, b.total_price, b.amount_paid, b.balance_amount,
                b.payment_type, b.payment_status,
                COALESCE(b.payment_fee, 0.00) AS payment_fee,
                COALESCE(b.payment_fee_percent, 0.00) AS payment_fee_percent,
                COALESCE(b.payment_method, 'Cash') AS payment_method,
                COALESCE(b.driver_fee, 0.00) AS driver_fee,
                COALESCE(b.calendar_color, '') AS calendar_color,
                COALESCE(b.destination, '') AS destination,
                COALESCE(b.rental_purpose, '') AS rental_purpose,
                b.merged_into_id,
                b.pre_merge_snapshot,
                v.brand, v.model, v.plate_number, v.vehicle_type, v.transmission, v.fuel_type, v.seats,
                v.daily_rate, v.status AS vehicle_status, v.location AS vehicle_location,
                COALESCE(NULLIF(TRIM(u.full_name), ''), NULLIF(TRIM(b.customer_name), ''), 'Customer') AS customer_name,
                COALESCE(NULLIF(TRIM(u.phone), ''), NULLIF(TRIM(b.customer_phone), ''), 'N/A') AS customer_phone,
                COALESCE(u.email, '') AS customer_email,
                COALESCE(NULLIF(TRIM(b.customer_address), ''), NULLIF(TRIM(ld.address), ''), NULLIF(TRIM(ld.issuing_country_state), ''), NULLIF(TRIM(CONCAT_WS(', ', NULLIF(u.barangay, ''), NULLIF(u.municipality, ''), NULLIF(u.province, ''))), ''), 'N/A') AS customer_address,
                COALESCE(NULLIF(TRIM(ld.emergency_contact_name), ''), NULLIF(TRIM(b.emergency_name), ''), '') AS emergency_contact_name,
                COALESCE(NULLIF(TRIM(ld.emergency_contact_phone), ''), NULLIF(TRIM(b.emergency_phone), ''), '') AS emergency_contact_phone
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            LEFT JOIN users u ON b.user_id = u.id
            LEFT JOIN license_details ld ON u.id = ld.user_id
            WHERE 1=1
        """
        params = []
        if not is_all and start and end:
            query += " AND b.start_date <= %s AND b.end_date >= %s"
            params.extend([end, start])
        
        if status_filter and status_filter.lower() in ('active', 'active_confirmed'):
            query += " AND LOWER(b.status) IN ('pending', 'confirmed', 'approved', 'picked up', 'ongoing', 'completed')"
        elif status_filter and status_filter.lower() not in ('all', ''):
            query += " AND LOWER(b.status) = %s"
            params.append(status_filter.lower())
        else:
            if not is_all:
                query += " AND LOWER(b.status) IN ('pending', 'confirmed', 'approved', 'picked up', 'ongoing', 'completed')"
            else:
                query += " AND LOWER(b.status) != 'deleted'"

        if vehicle_id and vehicle_id.lower() != 'all':
            query += " AND b.vehicle_id = %s"
            params.append(vehicle_id)

        query += " ORDER BY b.start_date ASC"
        cur.execute(query, tuple(params))
        b_rows = cur.fetchall()
        bookings = [dict(r) for r in b_rows]
        
        # 3. Generate Excel file
        from fleet_excel_generator import generate_fleet_excel
        excel_io = generate_fleet_excel(vehicles, bookings, start_date=start, end_date=end, is_all=is_all)
        
        # Filename
        if is_all:
            filename = "Autoride_Fleet_Monitoring_All_Records.xlsx"
        elif start and end:
            filename = f"Autoride_Fleet_Monitoring_{start}_to_{end}.xlsx"
        else:
            filename = f"Autoride_Fleet_Monitoring_{datetime.date.today().strftime('%Y-%m')}.xlsx"
            
        return send_file(
            excel_io,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        print(f"Error exporting fleet calendar excel: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


# ==================== FLEET CALENDAR EXCEL IMPORT & SMART RENTER MATCHING ====================
@app.route('/admin/fleet-calendar/import-preview', methods=['POST'])
@app.route('/api/admin/fleet-calendar/import-preview', methods=['POST'])
def import_fleet_calendar_preview():
    """
    Parses an uploaded Excel file (.xlsx) and matches vehicles and renter accounts.
    Returns preview summary with conflicts, matched vehicles, and matched renters.
    """
    try:
        import fleet_import
        cur = get_cursor()

        if 'file' in request.files:
            file_obj = request.files['file']
            if not file_obj or file_obj.filename == '':
                return jsonify({'error': 'No file uploaded'}), 400
            if not file_obj.filename.lower().endswith(('.xlsx', '.xls', '.csv')):
                return jsonify({'error': 'Uploaded file must be an Excel file (.xlsx, .xls) or CSV'}), 400
            file_obj.seek(0, os.SEEK_END)
            f_size = file_obj.tell()
            file_obj.seek(0)
            if f_size > 15 * 1024 * 1024:
                return jsonify({'error': 'Excel file exceeds maximum allowed size (15 MB)'}), 400
            raw_records = fleet_import.parse_fleet_excel_file(file_obj)
        elif request.is_json and 'records' in request.json:
            raw_records = request.json['records']
        else:
            return jsonify({'error': 'Please upload an Excel file (.xlsx)'}), 400

        if not raw_records:
            return jsonify({
                'error': 'No booking records could be extracted from this Excel file. Please ensure it follows the Autoride Monitoring grid format or standard booking list format.'
            }), 400

        result = fleet_import.match_and_validate_import_records(raw_records, cur)
        return jsonify(result), 200
    except Exception as e:
        print(f"Error previewing fleet calendar excel import: {e}")
        return jsonify({'error': f"Failed to parse Excel file: {str(e)}"}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/fleet-calendar/import-confirm', methods=['POST'])
@app.route('/api/admin/fleet-calendar/import-confirm', methods=['POST'])
def confirm_fleet_calendar_import():
    """
    Imports the verified records into the database with smart renter linking.
    """
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}
    records = data.get('records') or []
    auto_create_renters = data.get('auto_create_renters', True)
    requester_id = data.get('requester_id', 1)
    try:
        requester_id = int(requester_id)
    except (ValueError, TypeError):
        requester_id = 1

    if not records:
        return jsonify({'error': 'No records selected for import'}), 400

    if not isinstance(records, list):
        return jsonify({'error': 'Records must be a list'}), 400
    if len(records) > 2000:
        return jsonify({'error': 'Import batch exceeds maximum limit (2,000 records)'}), 400

    try:
        import fleet_import
        cur = get_cursor()

        res = fleet_import.execute_import_to_database(
            records_to_import=records,
            auto_create_renters=auto_create_renters,
            cur=cur,
            commit_fn=commit_db,
            admin_id=requester_id
        )

        try:
            admin_name = 'Admin'
            if requester_id:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (requester_id,))
                u_row = cur.fetchone()
                if u_row: admin_name = u_row['full_name']
            log_activity(
                admin_id=requester_id or 1,
                admin_name=admin_name,
                action='IMPORT_FLEET_BOOKINGS_EXCEL',
                target_type='FLEET_CALENDAR',
                target_id=0,
                details=f"Imported {res['imported_bookings']} bookings from Excel ({res['created_renters']} renter accounts auto-created)"
            )
        except Exception:
            pass

        return jsonify({
            'message': f"Successfully imported {res['imported_bookings']} bookings! ({res['created_renters']} new renter profiles created)",
            'imported_bookings': res['imported_bookings'],
            'created_renters': res['created_renters']
        }), 200
    except Exception as e:
        print(f"Error importing fleet calendar bookings: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/fleet-calendar/template-download', methods=['GET'])
@app.route('/api/admin/fleet-calendar/template-download', methods=['GET'])
def download_fleet_calendar_template():
    """Generates and serves a clean Excel template for importing bookings."""
    try:
        import fleet_import
        buf = fleet_import.create_sample_excel_template()
        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='Autoride_Fleet_Bookings_Template.xlsx'
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def is_consignor_request(data=None, *args, **kwargs):
    """Checks if the current session or request is from a Consignor account."""
    try:
        from flask import session, request
        user_obj = session.get('user') or {}
        role = user_obj.get('role') or session.get('role')
        if not role and data and isinstance(data, dict):
            role = data.get('role')
        if not role:
            admin_id = request.headers.get('X-Admin-Id') or (data.get('admin_id') if isinstance(data, dict) else None)
            if admin_id:
                cur = get_cursor()
                cur.execute("SELECT role FROM users WHERE id = %s", (int(admin_id),))
                u = cur.fetchone()
                if u:
                    role = u.get('role')
        return str(role).lower() == 'consignor'
    except Exception:
        return False


@app.route('/admin/bookings/<int:booking_id>/quick-pricing', methods=['PUT', 'POST'])
@app.route('/api/admin/bookings/<int:booking_id>/quick-pricing', methods=['PUT', 'POST'])
def update_booking_quick_pricing(booking_id):
    """Allows admin to update pricing, amount paid, payment status, and calendar color directly from Fleet Calendar."""
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access. Editing bookings is not permitted.", "code": "FORBIDDEN"}), 403
    try:
        cur = get_cursor()
        cur.execute("SELECT id, user_id, vehicle_id, start_date, end_date, total_price, amount_paid, balance_amount, payment_status, payment_method, calendar_color, COALESCE(NULLIF(TRIM(dispatch_note), ''), 'N/A') AS dispatch_note FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": "Booking not found"}), 404

        # Optional vehicle reassignment
        target_vehicle_id = data.get('vehicle_id')
        reassigned_vehicle = False
        old_vehicle_id = b.get('vehicle_id')
        target_veh_info = ""
        old_veh_info = ""
        if target_vehicle_id is not None and str(target_vehicle_id).strip():
            try:
                t_vid = int(target_vehicle_id)
                if t_vid != old_vehicle_id:
                    cur.execute("SELECT id, brand, model, plate_number, status FROM vehicles WHERE id = %s", (t_vid,))
                    target_veh = cur.fetchone()
                    if not target_veh:
                        return jsonify({"error": "Target vehicle not found"}), 404

                    # Check for schedule conflicts on target vehicle with minute precision
                    cur.execute("""
                        SELECT id, customer_name, start_date, start_time, end_date, end_time
                        FROM bookings
                        WHERE vehicle_id = %s
                          AND id != %s
                          AND LOWER(status) IN ('confirmed', 'approved', 'picked up', 'ongoing')
                          AND start_date <= %s
                          AND end_date >= %s
                    """, (t_vid, booking_id, b['end_date'], b['start_date']))
                    trans_candidates = cur.fetchall()
                    conflict = None
                    for tc in trans_candidates:
                        if check_booking_collision(
                            tc['start_date'], tc.get('start_time'), tc['end_date'], tc.get('end_time'),
                            b['start_date'], b.get('start_time'), b['end_date'], b.get('end_time')
                        ):
                            conflict = tc
                            break
                    if conflict:
                        conf_cname = conflict.get('customer_name') or 'another booking'
                        v_name = f"{target_veh.get('brand','')} {target_veh.get('model','')} ({target_veh.get('plate_number','')})".strip()
                        return jsonify({
                            "error": f"Cannot transfer to {v_name}: already booked by {conf_cname} ({conflict.get('start_date')} to {conflict.get('end_date')})."
                        }), 409

                    cur.execute("UPDATE bookings SET vehicle_id = %s WHERE id = %s", (t_vid, booking_id))
                    reassigned_vehicle = True
                    target_veh_info = f"{target_veh.get('brand','')} {target_veh.get('model','')} ({target_veh.get('plate_number','')})".strip()
                    if old_vehicle_id:
                        cur.execute("SELECT brand, model, plate_number FROM vehicles WHERE id = %s", (old_vehicle_id,))
                        old_veh = cur.fetchone()
                        if old_veh:
                            old_veh_info = f"{old_veh.get('brand','')} {old_veh.get('model','')} ({old_veh.get('plate_number','')})".strip()

                    # Update vehicle statuses
                    if (target_veh.get('status') or '').lower() not in ('maintenance', 'repair', 'sold'):
                        cur.execute("UPDATE vehicles SET status = 'Booked' WHERE id = %s", (t_vid,))

                    if old_vehicle_id:
                        cur.execute("""
                            SELECT id FROM bookings
                            WHERE vehicle_id = %s
                              AND id != %s
                              AND LOWER(status) IN ('confirmed', 'approved', 'picked up', 'ongoing')
                            LIMIT 1
                        """, (old_vehicle_id, booking_id))
                        has_remaining = cur.fetchone()
                        if not has_remaining:
                            cur.execute("UPDATE vehicles SET status = 'Available' WHERE id = %s AND LOWER(status) = 'booked'", (old_vehicle_id,))
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid vehicle_id"}), 400

        try:
            total_price = min(10000000.0, max(0.0, float(data.get('total_price') if data.get('total_price') is not None else (b['total_price'] or 0.0))))
            amount_paid = min(10000000.0, max(0.0, float(data.get('amount_paid') if data.get('amount_paid') is not None else (b['amount_paid'] or 0.0))))
            if data.get('balance_amount') is not None:
                balance_amount = min(10000000.0, max(0.0, float(data.get('balance_amount'))))
            else:
                balance_amount = max(0.0, total_price - amount_paid)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid price or amount values"}), 400

        payment_status = data.get('payment_status')
        if balance_amount <= 0 and total_price > 0 and amount_paid >= total_price:
            payment_status = 'Paid'
        elif not payment_status:
            if balance_amount <= 0 and total_price > 0:
                payment_status = 'Paid'
            elif amount_paid > 0 and balance_amount > 0:
                payment_status = 'Partially Paid'
            else:
                payment_status = b.get('payment_status') or 'Unpaid'
        else:
            payment_status = str(payment_status).strip()
            allowed_pay_statuses = ['Paid', 'Partially Paid', 'Unpaid', 'Refunded', 'Cancelled']
            if payment_status not in allowed_pay_statuses:
                return jsonify({"error": f"Invalid payment status. Allowed: {', '.join(allowed_pay_statuses)}"}), 400

        payment_method = str(data.get('payment_method') or b.get('payment_method') or 'Cash').strip()[:50]
        calendar_color = data.get('calendar_color') if 'calendar_color' in data else (b.get('calendar_color') or '')
        calendar_color = str(calendar_color or '').strip()[:20]
        apply_to_customer = data.get('apply_to_customer', False)

        cur.execute("""
            UPDATE bookings
            SET total_price = %s,
                amount_paid = %s,
                balance_amount = %s,
                payment_status = %s,
                payment_method = %s,
                calendar_color = %s
            WHERE id = %s
        """, (total_price, amount_paid, balance_amount, payment_status, payment_method, calendar_color, booking_id))

        existing_note = str(b.get('dispatch_note') or 'N/A').strip() or 'N/A'
        final_note = existing_note
        if 'dispatch_note' in data:
            new_note = str(data.get('dispatch_note') or '').strip()[:300] or 'N/A'
            if reassigned_vehicle and (new_note == 'N/A' or new_note == existing_note) and target_veh_info:
                new_note = (f"Dispatched {target_veh_info} instead of booked {old_veh_info}" if old_veh_info else f"Dispatched {target_veh_info}")[:300]
            final_note = new_note
            cur.execute("UPDATE bookings SET dispatch_note = %s WHERE id = %s", (final_note, booking_id))
        elif reassigned_vehicle and existing_note == 'N/A' and target_veh_info:
            final_note = (f"Dispatched {target_veh_info} instead of booked {old_veh_info}" if old_veh_info else f"Dispatched {target_veh_info}")[:300]
            cur.execute("UPDATE bookings SET dispatch_note = %s WHERE id = %s", (final_note, booking_id))

        # Update Dispatch Branch / Pickup Location if provided
        new_dispatch = (data.get('dispatch_location') or data.get('dispatch_branch') or '').strip()[:100]
        new_pickup = (data.get('pickup_location') or '').strip()[:100]
        if new_dispatch:
            cur.execute("UPDATE bookings SET dispatch_location = %s WHERE id = %s", (new_dispatch, booking_id))
            _ensure_location_exists(cur, new_dispatch)
        if new_pickup:
            cur.execute("UPDATE bookings SET pickup_location = %s WHERE id = %s", (new_pickup, booking_id))
            _ensure_location_exists(cur, new_pickup)

        if apply_to_customer and b.get('user_id') and calendar_color:
            cur.execute("""
                UPDATE bookings
                SET calendar_color = %s
                WHERE user_id = %s
            """, (calendar_color, b['user_id']))

        commit_db()

        requester_id = data.get('requester_id')
        try:
            admin_name = 'Admin'
            if requester_id:
                cur.execute("SELECT full_name FROM users WHERE id = %s", (requester_id,))
                u_row = cur.fetchone()
                if u_row: admin_name = u_row['full_name']
            log_activity(
                admin_id=requester_id or 1,
                admin_name=admin_name,
                action='UPDATE_FLEET_PRICING',
                target_type='FLEET_CALENDAR',
                target_id=booking_id,
                details=f"Updated Booking #{booking_id} on Fleet Calendar: Total ₱{total_price:,.2f}, Paid ₱{amount_paid:,.2f}, Bal ₱{balance_amount:,.2f}, Status: {payment_status}, Color: {calendar_color or 'default'}"
            )
        except Exception:
            pass

        return jsonify({
            "message": "Pricing and color updated successfully",
            "booking": {
                "id": booking_id,
                "total_price": total_price,
                "amount_paid": amount_paid,
                "balance_amount": balance_amount,
                "payment_status": payment_status,
                "payment_method": payment_method,
                "calendar_color": calendar_color,
                "dispatch_note": final_note
            }
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        if 'cur' in locals(): cur.close()

# ==================== PENALTIES ====================
# ─── Smart Booking Merge & Calendar Typo Management ───────────────────
@app.route('/admin/bookings/merge', methods=['POST'])
@app.route('/api/admin/bookings/merge', methods=['POST'])
def merge_bookings():
    """
    Combines two adjacent/split bookings (even with typo in customer name) into one continuous booking.
    Reassigns payments, calculates combined duration and price, archives secondary booking,
    and logs the activity.
    """
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access.", "code": "FORBIDDEN"}), 403

    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    primary_id = data.get('primary_id') or data.get('primary_booking_id')
    secondary_id = data.get('secondary_id') or data.get('secondary_booking_id')
    unified_name = (data.get('unified_customer_name') or '').strip()
    admin_id = data.get('admin_id') or 1
    admin_name = data.get('admin_name') or 'Admin'

    if not primary_id or not secondary_id or primary_id == secondary_id:
        return jsonify({"error": "Two different booking IDs (primary and secondary) are required."}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT * FROM bookings WHERE id = %s", (primary_id,))
        b1 = cur.fetchone()
        cur.execute("SELECT * FROM bookings WHERE id = %s", (secondary_id,))
        b2 = cur.fetchone()

        if not b1 or not b2:
            return jsonify({"error": "One or both bookings could not be found."}), 404

        # Calculate merged dates
        s1 = str(b1['start_date'])
        s2 = str(b2['start_date'])
        e1 = str(b1['end_date'])
        e2 = str(b2['end_date'])

        # Earliest start
        if s1 < s2 or (s1 == s2 and str(b1.get('start_time') or '') <= str(b2.get('start_time') or '')):
            merged_start_date = b1['start_date']
            merged_start_time = b1.get('start_time') or '08:00'
        else:
            merged_start_date = b2['start_date']
            merged_start_time = b2.get('start_time') or '08:00'

        # Latest end
        if e1 > e2 or (e1 == e2 and str(b1.get('end_time') or '') >= str(b2.get('end_time') or '')):
            merged_end_date = b1['end_date']
            merged_end_time = b1.get('end_time') or '18:00'
        else:
            merged_end_date = b2['end_date']
            merged_end_time = b2.get('end_time') or '18:00'

        # Financial merge
        tot1 = float(b1.get('total_price') or 0)
        tot2 = float(b2.get('total_price') or 0)
        paid1 = float(b1.get('amount_paid') or 0)
        paid2 = float(b2.get('amount_paid') or 0)

        merged_total = tot1 + tot2
        merged_paid = paid1 + paid2
        merged_balance = max(0.0, merged_total - merged_paid)
        merged_payment_status = 'Paid' if merged_paid >= merged_total and merged_total > 0 else ('Partially Paid' if merged_paid > 0 else 'Unpaid')

        # Customer name
        final_cust_name = unified_name or b1.get('customer_name') or b2.get('customer_name') or 'Customer'

        # Record pre-merge snapshot for full Undo / Unmerge capability
        try:
            cur.execute("SELECT id FROM payments WHERE booking_id = %s", (secondary_id,))
            sec_pay_ids = [r['id'] for r in cur.fetchall()]
        except Exception:
            sec_pay_ids = []

        import json
        pre_merge_snapshot = {
            "primary": {
                "id": b1['id'],
                "start_date": str(b1['start_date']),
                "start_time": str(b1.get('start_time') or '08:00'),
                "end_date": str(b1['end_date']),
                "end_time": str(b1.get('end_time') or '18:00'),
                "customer_name": b1.get('customer_name'),
                "total_price": float(b1.get('total_price') or 0),
                "amount_paid": float(b1.get('amount_paid') or 0),
                "balance_amount": float(b1.get('balance_amount') or 0),
                "payment_status": b1.get('payment_status'),
                "rental_purpose": b1.get('rental_purpose')
            },
            "secondary": {
                "id": b2['id'],
                "status": b2.get('status') or 'Confirmed',
                "customer_name": b2.get('customer_name'),
                "start_date": str(b2['start_date']),
                "start_time": str(b2.get('start_time') or '08:00'),
                "end_date": str(b2['end_date']),
                "end_time": str(b2.get('end_time') or '18:00'),
                "total_price": float(b2.get('total_price') or 0),
                "amount_paid": float(b2.get('amount_paid') or 0),
                "balance_amount": float(b2.get('balance_amount') or 0),
                "payment_status": b2.get('payment_status'),
                "payment_ids": sec_pay_ids
            }
        }

        # Update primary booking
        cur.execute("""
            UPDATE bookings
            SET start_date = %s,
                start_time = %s,
                end_date = %s,
                end_time = %s,
                customer_name = %s,
                total_price = %s,
                amount_paid = %s,
                balance_amount = %s,
                payment_status = %s,
                rental_purpose = COALESCE(NULLIF(rental_purpose, ''), 'Merged Multi-Day Booking'),
                pre_merge_snapshot = %s
            WHERE id = %s
        """, (
            merged_start_date, merged_start_time,
            merged_end_date, merged_end_time,
            final_cust_name,
            merged_total, merged_paid, merged_balance,
            merged_payment_status,
            json.dumps(pre_merge_snapshot),
            primary_id
        ))

        # Re-link payments from secondary to primary
        try:
            cur.execute("UPDATE payments SET booking_id = %s WHERE booking_id = %s", (primary_id, secondary_id))
        except Exception:
            pass

        # Archive secondary booking and mark merged_into_id
        cur.execute("""
            UPDATE bookings
            SET is_archived = TRUE,
                status = 'Archived',
                archived_at = NOW(),
                archived_by = %s,
                archive_reason = %s,
                merged_into_id = %s
            WHERE id = %s
        """, (
            admin_name,
            f"Merged into Booking #{primary_id} ({final_cust_name})",
            primary_id,
            secondary_id
        ))

        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action='BOOKING_MERGED',
            target_type='BOOKING',
            target_id=str(primary_id),
            details=f"Merged Booking #{secondary_id} into #{primary_id}. New Range: {merged_start_date} to {merged_end_date}, Total: ₱{merged_total:,.2f}"
        )

        return jsonify({
            "success": True,
            "message": f"Successfully merged Booking #{secondary_id} into #{primary_id}.",
            "primary_id": primary_id,
            "secondary_id": secondary_id,
            "merged_booking": {
                "id": primary_id,
                "customer_name": final_cust_name,
                "start_date": str(merged_start_date),
                "end_date": str(merged_end_date),
                "total_price": merged_total,
                "amount_paid": merged_paid,
                "payment_status": merged_payment_status
            }
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/admin/bookings/<int:booking_id>/unmerge', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/unmerge', methods=['POST'])
def unmerge_booking(booking_id):
    """
    Undoes a previous booking merge.
    Restores primary booking to original dates and pricing.
    Restores secondary booking from archived status back to active confirmed status.
    Restores payments back to their original bookings.
    """
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access.", "code": "FORBIDDEN"}), 403

    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    admin_id = data.get('admin_id') or 1
    admin_name = data.get('admin_name') or 'Admin'

    try:
        cur = get_cursor()
        cur.execute("SELECT * FROM bookings WHERE id = %s", (booking_id,))
        b1 = cur.fetchone()
        if not b1:
            return jsonify({"error": f"Booking #{booking_id} not found."}), 404

        import json
        snapshot = None
        if b1.get('pre_merge_snapshot'):
            try:
                snapshot = b1['pre_merge_snapshot'] if isinstance(b1['pre_merge_snapshot'], dict) else json.loads(b1['pre_merge_snapshot'])
            except Exception:
                pass

        b2 = None
        if snapshot and snapshot.get('secondary') and snapshot['secondary'].get('id'):
            cur.execute("SELECT * FROM bookings WHERE id = %s", (snapshot['secondary']['id'],))
            b2 = cur.fetchone()

        if not b2:
            # Find by merged_into_id or archive_reason
            cur.execute("""
                SELECT * FROM bookings 
                WHERE merged_into_id = %s 
                   OR (is_archived = TRUE AND archive_reason LIKE %s)
                ORDER BY id DESC LIMIT 1
            """, (booking_id, f"Merged into Booking #{booking_id}%"))
            b2 = cur.fetchone()

        if not b2:
            return jsonify({"error": f"No merged secondary booking found for Booking #{booking_id}."}), 400

        secondary_id = b2['id']

        # Determine restoration values
        b2_s = str(b2['start_date'])
        b2_e = str(b2['end_date'])
        p_snap = snapshot.get('primary') if snapshot else None
        s_snap = snapshot.get('secondary') if snapshot else None

        # Financial restoration
        if p_snap:
            restored_tot = float(p_snap.get('total_price') or 0)
            restored_paid = float(p_snap.get('amount_paid') or 0)
            restored_bal = float(p_snap.get('balance_amount') or 0)
            restored_pay_status = p_snap.get('payment_status') or 'Paid'
            restored_cust = p_snap.get('customer_name') or b1.get('customer_name')
            restored_purpose = p_snap.get('rental_purpose')
        else:
            b2_tot = float(b2.get('total_price') or 0)
            b2_paid = float(b2.get('amount_paid') or 0)
            restored_tot = max(0.0, float(b1.get('total_price') or 0) - b2_tot)
            restored_paid = max(0.0, float(b1.get('amount_paid') or 0) - b2_paid)
            restored_bal = max(0.0, restored_tot - restored_paid)
            restored_pay_status = 'Paid' if restored_paid >= restored_tot and restored_tot > 0 else ('Partially Paid' if restored_paid > 0 else 'Unpaid')
            restored_cust = b1.get('customer_name')
            restored_purpose = None

        restored_b2_status = (s_snap.get('status') if s_snap else None) or ('Confirmed' if b2.get('status') == 'Archived' else (b2.get('status') or 'Confirmed'))
        b2_pay_ids = s_snap.get('payment_ids') if s_snap else []

        # Mathematical date separation: ensure primary and secondary do not overlap
        b1_curr_s = str(p_snap.get('start_date') if p_snap else b1['start_date'])
        if b1_curr_s <= b2_s:
            # Primary was the earlier booking (e.g. Nov 2 to Nov 3)
            # Secondary was the later booking (e.g. Nov 3 to Nov 4)
            restored_s_date = b1_curr_s
            restored_s_time = (p_snap.get('start_time') if p_snap else None) or b1.get('start_time') or '08:00'
            p_snap_end = str(p_snap.get('end_date')) if (p_snap and p_snap.get('end_date')) else ''
            if p_snap_end and p_snap_end <= b2_s:
                restored_e_date = p_snap_end
            else:
                restored_e_date = b2['start_date']
            restored_e_time = (p_snap.get('end_time') if p_snap else None) or b1.get('start_time') or '18:00'
        else:
            # Secondary was the earlier booking
            # Primary was the later booking
            restored_e_date = str(p_snap.get('end_date') if p_snap else b1['end_date'])
            restored_e_time = (p_snap.get('end_time') if p_snap else None) or b1.get('end_time') or '18:00'
            p_snap_start = str(p_snap.get('start_date')) if (p_snap and p_snap.get('start_date')) else ''
            if p_snap_start and p_snap_start >= b2_e:
                restored_s_date = p_snap_start
            else:
                restored_s_date = b2['end_date']
            restored_s_time = (p_snap.get('start_time') if p_snap else None) or b2.get('end_time') or '08:00'

        # 1. Update primary booking b1 (revert back)
        cur.execute("""
            UPDATE bookings
            SET start_date = %s,
                start_time = %s,
                end_date = %s,
                end_time = %s,
                customer_name = %s,
                total_price = %s,
                amount_paid = %s,
                balance_amount = %s,
                payment_status = %s,
                rental_purpose = %s,
                pre_merge_snapshot = NULL
            WHERE id = %s
        """, (
            restored_s_date, restored_s_time,
            restored_e_date, restored_e_time,
            restored_cust,
            restored_tot, restored_paid, restored_bal,
            restored_pay_status,
            restored_purpose,
            booking_id
        ))

        # 2. Update secondary booking b2 (unarchive and restore)
        cur.execute("""
            UPDATE bookings
            SET is_archived = FALSE,
                status = %s,
                archived_at = NULL,
                archived_by = NULL,
                archive_reason = NULL,
                merged_into_id = NULL
            WHERE id = %s
        """, (restored_b2_status, secondary_id))

        # 3. Re-link payments back to secondary if known
        if b2_pay_ids:
            try:
                cur.execute("UPDATE payments SET booking_id = %s WHERE id = ANY(%s)", (secondary_id, b2_pay_ids))
            except Exception:
                pass

        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action='BOOKING_UNMERGED',
            target_type='BOOKING',
            target_id=str(booking_id),
            details=f"Undid merge between Booking #{booking_id} and #{secondary_id}. Both bookings restored."
        )

        return jsonify({
            "success": True,
            "message": f"Successfully unmerged Booking #{booking_id} and #{secondary_id}.",
            "primary_id": booking_id,
            "secondary_id": secondary_id
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()



@app.route('/admin/bookings/<int:booking_id>/quick-rename', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/quick-rename', methods=['POST'])
def quick_rename_booking(booking_id):
    """Allows admin to correct customer name typos directly from the Fleet Calendar Quick Modal."""
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access.", "code": "FORBIDDEN"}), 403

    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    new_name = (data.get('customer_name') or '').strip()
    if not new_name or len(new_name) < 2:
        return jsonify({"error": "Valid customer name (at least 2 characters) is required."}), 400

    admin_id = data.get('admin_id') or 1
    admin_name = data.get('admin_name') or 'Admin'

    try:
        cur = get_cursor()
        cur.execute("SELECT id, customer_name FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{booking_id} not found."}), 404

        old_name = b.get('customer_name') or ''
        cur.execute("UPDATE bookings SET customer_name = %s WHERE id = %s", (new_name, booking_id))
        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action='BOOKING_RENAMED',
            target_type='BOOKING',
            target_id=str(booking_id),
            details=f"Corrected customer typo from '{old_name}' to '{new_name}'"
        )

        return jsonify({
            "success": True,
            "booking_id": booking_id,
            "old_name": old_name,
            "customer_name": new_name,
            "message": f"Customer name updated to '{new_name}'."
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/bookings/<int:booking_id>/quick-delete', methods=['POST', 'DELETE'])
@app.route('/api/admin/bookings/<int:booking_id>/quick-delete', methods=['POST', 'DELETE'])
def quick_delete_booking(booking_id):
    """Allows admin to safely delete/archive an accidental or duplicate booking from the Fleet Calendar."""
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access.", "code": "FORBIDDEN"}), 403

    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    admin_id = data.get('admin_id') or 1
    admin_name = data.get('admin_name') or 'Admin'
    reason = (data.get('reason') or 'Deleted via Fleet Calendar').strip()

    try:
        cur = get_cursor()
        cur.execute("SELECT id, customer_name, status, is_archived FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{booking_id} not found."}), 404

        # Archive/delete booking
        cur.execute("""
            UPDATE bookings
            SET is_archived = TRUE,
                status = 'Archived',
                archived_at = NOW(),
                archived_by = %s,
                archive_reason = %s
            WHERE id = %s
        """, (admin_name, reason, booking_id))
        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action='BOOKING_DELETED_CALENDAR',
            target_type='BOOKING',
            target_id=str(booking_id),
            details=f"Archived Booking #{booking_id} ({b.get('customer_name')}). Reason: {reason}"
        )

        return jsonify({
            "success": True,
            "booking_id": booking_id,
            "message": f"Booking #{booking_id} has been safely archived/deleted."
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/bookings/<int:booking_id>/penalties', methods=['GET'])
@app.route('/api/admin/bookings/<int:booking_id>/penalties', methods=['GET'])
def get_booking_penalties(booking_id):
    try:
        cur = get_cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS booking_penalties (id SERIAL PRIMARY KEY, booking_id INT, charge_type VARCHAR(50), penalty_type VARCHAR(50), amount DECIMAL(10,2) DEFAULT 0, notes TEXT, description TEXT, created_by INT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
        cur.execute("ALTER TABLE booking_penalties ADD COLUMN IF NOT EXISTS charge_type VARCHAR(50);")
        cur.execute("ALTER TABLE booking_penalties ADD COLUMN IF NOT EXISTS penalty_type VARCHAR(50);")
        cur.execute("ALTER TABLE booking_penalties ADD COLUMN IF NOT EXISTS notes TEXT;")
        cur.execute("ALTER TABLE booking_penalties ADD COLUMN IF NOT EXISTS description TEXT;")
        
        cur.execute("""
            SELECT id, booking_id, 
                   COALESCE(charge_type, penalty_type, 'other') as charge_type,
                   COALESCE(penalty_type, charge_type, 'other') as penalty_type,
                   amount, 
                   COALESCE(notes, description, '') as notes,
                   COALESCE(description, notes, '') as description,
                   created_at
            FROM booking_penalties
            WHERE booking_id = %s
            ORDER BY created_at ASC
        """, (booking_id,))
        rows = cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d['amount'] = float(d['amount']) if d['amount'] is not None else 0.0
            d['created_at'] = str(d['created_at'])
            result.append(d)
        return jsonify(result), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/bookings/<int:booking_id>/social-media', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/social-media', methods=['POST'])
def update_booking_social_media(booking_id):
    """Allows admin to update customer social media platform and account name."""
    data = request.json or {}
    if is_consignor_request(data):
        return jsonify({"error": "Consignors have read-only monitoring access.", "code": "FORBIDDEN"}), 403

    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    platform = (data.get('platform') or '').strip()
    account = (data.get('account') or '').strip()
    link = (data.get('link') or '').strip()
    admin_id = data.get('admin_id') or 1
    admin_name = data.get('admin_name') or 'Admin'

    try:
        cur = get_cursor()
        try:
            cur.execute("""
                ALTER TABLE bookings ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
                ALTER TABLE users ADD COLUMN IF NOT EXISTS social_media_link VARCHAR(500) DEFAULT '';
            """)
            commit_db()
        except Exception:
            rollback_db()
        cur.execute("SELECT id, user_id FROM bookings WHERE id = %s", (booking_id,))
        b = cur.fetchone()
        if not b:
            return jsonify({"error": f"Booking #{booking_id} not found."}), 404

        cur.execute("""
            UPDATE bookings
            SET social_media_platform = %s, social_media_account = %s, social_media_link = %s
            WHERE id = %s
        """, (platform, account, link, booking_id))

        if b.get('user_id'):
            cur.execute("""
                UPDATE users
                SET social_media_platform = %s, social_media_account = %s, social_media_link = %s
                WHERE id = %s
            """, (platform, account, link, b['user_id']))

        commit_db()

        log_activity(
            admin_id=admin_id,
            admin_name=admin_name,
            action='BOOKING_SOCIAL_MEDIA_UPDATED',
            target_type='BOOKING',
            target_id=booking_id,
            details=f"Social media updated to: {platform} - {account} ({link})"
        )

        return jsonify({
            "message": "Social media updated successfully.",
            "platform": platform,
            "account": account,
            "link": link
        })
    except Exception as e:
        rollback_db()
        return jsonify({"error": f"Failed to update social media: {str(e)}"}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/bookings/<int:booking_id>/penalties', methods=['POST'])
@app.route('/api/admin/bookings/<int:booking_id>/penalties', methods=['POST'])
def add_booking_penalty(booking_id):
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp

    data = request.json or {}
    charge_type = data.get('charge_type')
    amount = data.get('amount')
    notes = data.get('notes')
    admin_id = data.get('admin_id')
    
    if not charge_type or amount is None:
        return jsonify({'error': 'Charge type and amount required'}), 400

    charge_type = str(charge_type).strip()[:50]
    try:
        admin_id = int(admin_id) if admin_id else None
    except (ValueError, TypeError):
        admin_id = None
    try:
        amt_float = float(amount)
        if amt_float < 0 or amt_float > 100000:
            return jsonify({'error': 'Penalty amount must be between 0 and 100,000 PHP'}), 400
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid penalty amount'}), 400
    if notes and len(str(notes)) > 250:
        return jsonify({'error': 'Notes cannot exceed 250 characters'}), 400
        
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS penalty_amount DECIMAL(10,2) DEFAULT 0")
        cur.execute(
            "INSERT INTO booking_penalties (booking_id, charge_type, amount, notes, created_by) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (booking_id, charge_type, float(amount), notes, admin_id)
        )
        new_id = cur.fetchone()['id']
        
        # Update booking penalty amount
        cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (booking_id,))
        total_penalty = cur.fetchone()['total']
        
        # Recalculate balance
        cur.execute("SELECT total_price, amount_paid FROM bookings WHERE id = %s", (booking_id,))
        bk = cur.fetchone()
        new_balance = float(bk['total_price']) + float(total_penalty) - float(bk['amount_paid'])
        
        payment_status = 'Unpaid'
        if new_balance <= 0:
            payment_status = 'Paid'
            new_balance = 0.0
        elif float(bk['amount_paid']) > 0:
            payment_status = 'Partially Paid'
            
        cur.execute(
            "UPDATE bookings SET penalty_amount = %s, balance_amount = %s, payment_status = %s WHERE id = %s",
            (float(total_penalty), new_balance, payment_status, booking_id)
        )
        commit_db()
        return jsonify({'message': 'Penalty added', 'id': new_id}), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

@app.route('/admin/penalties/<int:p_id>', methods=['PUT'])
@app.route('/api/admin/penalties/<int:p_id>', methods=['PUT'])
def edit_penalty(p_id):
    """Admin edits or waives a penalty charge, updating booking balance."""
    is_authorized, err_resp = verify_admin_access()
    if not is_authorized:
        return err_resp
    data = request.json or {}
    new_amount = data.get('amount')
    new_notes = str(data.get('notes') or '').strip()[:250] if data.get('notes') else None
    new_charge_type = str(data.get('charge_type') or '').strip()[:50] if data.get('charge_type') else None
    admin_id = data.get('admin_id')

    if new_amount is None:
        return jsonify({'error': 'Amount is required'}), 400

    try:
        new_amount_val = max(0.0, min(100000.0, float(new_amount)))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid penalty amount'}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT booking_id, amount, charge_type FROM booking_penalties WHERE id = %s", (p_id,))
        p_row = cur.fetchone()
        if not p_row:
            return jsonify({'error': 'Penalty not found'}), 404
        booking_id = p_row['booking_id']

        update_fields = ["amount = %s"]
        params = [new_amount_val]

        if new_notes is not None:
            update_fields.append("notes = %s")
            update_fields.append("description = %s")
            params.extend([new_notes, new_notes])
        if new_charge_type:
            update_fields.append("charge_type = %s")
            update_fields.append("penalty_type = %s")
            params.extend([new_charge_type, new_charge_type])

        params.append(p_id)
        cur.execute(f"UPDATE booking_penalties SET {', '.join(update_fields)} WHERE id = %s", tuple(params))

        # Recalculate booking penalties and balance
        cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (booking_id,))
        total_penalty = float(cur.fetchone()['total'] or 0)

        cur.execute("SELECT total_price, amount_paid, user_id FROM bookings WHERE id = %s", (booking_id,))
        bk = cur.fetchone()
        if bk:
            tp = float(bk['total_price'] or 0)
            ap = float(bk['amount_paid'] or 0)
            new_balance = max(0.0, tp + total_penalty - ap)
            payment_status = 'Paid' if new_balance <= 0 else ('Partially Paid' if ap > 0 else 'Unpaid')
            cur.execute("""
                UPDATE bookings
                SET penalty_amount = %s, balance_amount = %s, payment_status = %s
                WHERE id = %s
            """, (total_penalty, new_balance, payment_status, booking_id))

            # In-app notification to customer about adjustment
            try:
                from notifications import Notification_Service
                ns = Notification_Service()
                ns.notify_user(
                    bk['user_id'],
                    'Penalty Fee Adjusted',
                    f'Booking #{booking_id}: Your penalty charge has been adjusted to PHP {float(new_amount):,.2f}. Updated balance: PHP {new_balance:,.2f}.',
                    'penalty_adjusted'
                )
            except Exception:
                pass

        commit_db()
        return jsonify({
            'message': 'Penalty updated successfully',
            'penalty_id': p_id,
            'booking_id': booking_id,
            'new_amount': float(new_amount),
            'total_penalty': total_penalty,
            'new_balance': new_balance if bk else 0.0
        }), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/penalties/<int:p_id>', methods=['DELETE'])
@app.route('/api/admin/penalties/<int:p_id>', methods=['DELETE'])
def delete_penalty(p_id):
    try:
        cur = get_cursor()
        cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS penalty_amount DECIMAL(10,2) DEFAULT 0")
        cur.execute("SELECT booking_id FROM booking_penalties WHERE id = %s", (p_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'Penalty not found'}), 404
        booking_id = row['booking_id']
        
        cur.execute("DELETE FROM booking_penalties WHERE id = %s", (p_id,))
        
        # Update booking penalty amount
        cur.execute("SELECT COALESCE(SUM(amount), 0) as total FROM booking_penalties WHERE booking_id = %s", (booking_id,))
        total_penalty = cur.fetchone()['total']
        
        # Recalculate balance
        cur.execute("SELECT total_price, amount_paid FROM bookings WHERE id = %s", (booking_id,))
        bk = cur.fetchone()
        new_balance = float(bk['total_price']) + float(total_penalty) - float(bk['amount_paid'])
        
        payment_status = 'Unpaid'
        if new_balance <= 0:
            payment_status = 'Paid'
            new_balance = 0.0
        elif float(bk['amount_paid']) > 0:
            payment_status = 'Partially Paid'
            
        cur.execute(
            "UPDATE bookings SET penalty_amount = %s, balance_amount = %s, payment_status = %s WHERE id = %s",
            (float(total_penalty), new_balance, payment_status, booking_id)
        )
        commit_db()
        return jsonify({'message': 'Penalty deleted'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()

def get_blackout_conflicts(start_date, end_date, vehicle_id=None):
    """Helper to check if dates conflict with blackout dates"""
    try:
        cur = get_cursor()
        query = "SELECT id, reason, start_date, end_date, affected_vehicles FROM blackout_dates WHERE start_date <= %s AND end_date >= %s"
        cur.execute(query, (end_date, start_date))
        blackouts = cur.fetchall()
        for b in blackouts:
            if not b.get('affected_vehicles') or b['affected_vehicles'] == 'all':
                return b
            if vehicle_id:
                affected = [v.strip() for v in b['affected_vehicles'].split(',')]
                if str(vehicle_id) in affected:
                    return b
        return None
    except Exception as e:
        print(f'Blackout check error: {e}')
        return None
    finally:
        if 'cur' in locals(): cur.close()


# ── GOOGLE OAUTH SMTP ROUTER FOR SYSTEM NOTIFICATIONS ──

@app.route('/admin/smtp/auth-url', methods=['GET'])
@app.route('/api/admin/smtp/auth-url', methods=['GET'])
def get_smtp_auth_url():
    """Generates the Google OAuth authorization URL to link the system email."""
    import urllib.parse
    client_id = GOOGLE_CLIENT_ID
    redirect_uri = f"{APP_BASE_URL.rstrip('/')}/api/admin/smtp/callback"
    scopes = "https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/userinfo.email"
    
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': scopes,
        'access_type': 'offline',
        'prompt': 'consent'
    }
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
    return jsonify({"auth_url": url}), 200


@app.route('/admin/smtp/callback', methods=['GET'])
@app.route('/api/admin/smtp/callback', methods=['GET'])
def smtp_oauth_callback():
    """Handles the OAuth callback from Google, exchanges the code for tokens, and saves them."""
    code = request.args.get('code')
    error = request.args.get('error')
    
    if error:
        return f"OAuth Error: {error}. Please close this window and try again.", 400
        
    if not code:
        return "Authorization code missing.", 400
        
    try:
        import requests
        import time
        
        # 1. Exchange auth code for tokens
        redirect_uri = f"{APP_BASE_URL.rstrip('/')}/api/admin/smtp/callback"
        token_data = {
            'code': code,
            'client_id': GOOGLE_CLIENT_ID,
            'client_secret': GOOGLE_CLIENT_SECRET,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code'
        }
        res = requests.post('https://oauth2.googleapis.com/token', data=token_data)
        tokens = res.json()
        
        if 'error' in tokens:
            return f"Error exchanging code: {tokens.get('error_description', tokens['error'])}", 400
            
        access_token = tokens.get('access_token')
        refresh_token = tokens.get('refresh_token')
        expires_in = tokens.get('expires_in', 3600)
        expiry_ts = int(time.time()) + int(expires_in)
        
        if not access_token:
            return "Failed to retrieve access token.", 400
            
        # 2. Call Google userInfo API to get the email address of this Gmail account
        headers = {'Authorization': f"Bearer {access_token}"}
        user_info_res = requests.get('https://www.googleapis.com/oauth2/v2/userinfo', headers=headers)
        user_info = user_info_res.json()
        email = user_info.get('email')
        
        if not email:
            return "Failed to retrieve email address from authorized Google account.", 400
            
        # 3. Save to database settings table
        cur = get_cursor()
        cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_email'", (email,))
        cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_access_token'", (access_token,))
        cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_token_expiry'", (str(expiry_ts),))
        
        if refresh_token:
            cur.execute("UPDATE settings SET value = %s WHERE key = 'smtp_oauth_refresh_token'", (refresh_token,))
            
        commit_db()
        
        return f"""
        <html>
        <head>
            <title>Authentication Successful</title>
            <script>
                window.onload = function() {{
                    if (window.opener) {{
                        window.opener.postMessage("smtp_oauth_success", "*");
                        window.close();
                    }} else {{
                        window.location.href = "{APP_BASE_URL.rstrip('/')}/admin_app/index.html#settings";
                    }}
                }};
            </script>
        </head>
        <body style="font-family: sans-serif; text-align: center; padding-top: 50px;">
            <h2 style="color: #00B14F;">Gmail Linked Successfully!</h2>
            <p>You can close this window now. Redirecting back to settings...</p>
        </body>
        </html>
        """
    except Exception as e:
        return f"Callback Processing Error: {str(e)}", 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/smtp/status', methods=['GET'])
@app.route('/api/admin/smtp/status', methods=['GET'])
def get_smtp_oauth_status():
    """Returns the email address of the currently linked Gmail account, if any, and tests token validity."""
    try:
        cur = get_cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_email'")
        row = cur.fetchone()
        email = row['value'] if row else ''
        
        cur.execute("SELECT value FROM settings WHERE key = 'smtp_oauth_refresh_token'")
        rt_row = cur.fetchone()
        refresh_token = rt_row['value'] if rt_row else ''
        is_linked = bool(email and refresh_token)
        
        secret = os.environ.get('GOOGLE_CLIENT_SECRET', GOOGLE_CLIENT_SECRET or '')
        secret_mask = f"len={len(secret)}, start={secret[:3]}...{secret[-3:]}" if secret else "NOT_SET"
        
        is_valid = False
        token_error = ""
        if is_linked and secret and refresh_token:
            import requests
            try:
                res = requests.post("https://oauth2.googleapis.com/token", data={
                    'client_id': GOOGLE_CLIENT_ID,
                    'client_secret': secret,
                    'refresh_token': refresh_token,
                    'grant_type': 'refresh_token'
                }, timeout=5)
                if res.status_code == 200:
                    is_valid = True
                else:
                    err_json = res.json() if res.headers.get('content-type', '').startswith('application/json') else {}
                    token_error = err_json.get('error_description') or err_json.get('error') or "Expired or revoked by Google"
            except Exception as ex:
                token_error = str(ex)
        
        # Check manual SMTP
        cur.execute("SELECT key, value FROM settings WHERE key IN ('smtp_user', 'smtp_pass')")
        db_smtp = {r['key']: r['value'] for r in cur.fetchall()}
        smtp_user = db_smtp.get('smtp_user') or EMAIL_USER or ""
        has_smtp_pass = bool(db_smtp.get('smtp_pass') or EMAIL_PASS)
        
        return jsonify({
            "is_linked": is_linked,
            "is_valid": is_valid,
            "email": email if is_linked else "",
            "token_error": token_error,
            "has_manual_smtp": bool(smtp_user and has_smtp_pass),
            "manual_smtp_user": smtp_user,
            "client_secret_diag": secret_mask
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/smtp/disconnect', methods=['POST'])
@app.route('/api/admin/smtp/disconnect', methods=['POST'])
def disconnect_smtp_oauth():
    """Clears SMTP OAuth tokens and email from settings."""
    try:
        cur = get_cursor()
        cur.execute("UPDATE settings SET value = '' WHERE key IN ('smtp_oauth_email', 'smtp_oauth_refresh_token', 'smtp_oauth_access_token', 'smtp_oauth_token_expiry')")
        commit_db()
        return jsonify({"message": "Gmail account disconnected successfully"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/smtp/manual-save', methods=['POST'])
@app.route('/api/admin/smtp/manual-save', methods=['POST'])
def save_manual_smtp():
    """Saves manual Gmail App Password or SMTP credentials to settings table."""
    data = request.get_json(silent=True) or {}
    smtp_user = (data.get('email') or data.get('smtp_user') or '').strip()
    smtp_pass = (data.get('app_password') or data.get('smtp_pass') or '').strip().replace(' ', '')
    
    if not smtp_user or not smtp_pass:
        return jsonify({'error': 'Email address and App Password are required', 'success': False}), 400
        
    try:
        cur = get_cursor()
        for k, v in [('smtp_user', smtp_user), ('smtp_pass', smtp_pass)]:
            cur.execute("""
                INSERT INTO settings (key, value)
                VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (k, v))
        commit_db()
        return jsonify({'message': 'Manual SMTP credentials saved successfully', 'success': True}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if 'cur' in locals(): cur.close()


@app.route('/admin/smtp/test-send', methods=['GET', 'POST'])
@app.route('/api/admin/smtp/test-send', methods=['GET', 'POST'])
def test_send_smtp_email():
    """Diagnostic endpoint to test email sending and see exact failure points."""
    target = request.args.get('email') or (request.get_json(silent=True) or {}).get('email') or 'ashongbalatong6@gmail.com'
    diag = {}
    try:
        cur = get_cursor()
        cur.execute("SELECT key, value FROM settings WHERE key LIKE 'smtp_oauth%'")
        settings_map = {r['key']: r['value'] for r in cur.fetchall()}
        diag['oauth_email'] = settings_map.get('smtp_oauth_email')
        diag['has_refresh_token'] = bool(settings_map.get('smtp_oauth_refresh_token'))
        
        # Test unified send with explicit trace
        traces = []
        def log_trace(msg):
            traces.append(str(msg))
            print(msg)
            
        send_ok = send_email_notifications(target, "Diagnostic Test from Autoride", "This is a diagnostic email from Autoride System to verify email notifications.", trace_callback=log_trace)
        diag['success'] = bool(send_ok)
        diag['message'] = 'Test email sent successfully!' if send_ok else 'Failed to send email. Check credentials/App Password.'
        diag['unified_send_result'] = send_ok
        diag['traces'] = traces
        
        return jsonify(diag), (200 if send_ok else 400)
    except Exception as e:
        diag['success'] = False
        diag['error'] = str(e)
        return jsonify(diag), 500
    finally:
        if 'cur' in locals(): cur.close()




# ==================== DYNAMIC STAFF PERMISSIONS & REQUESTS ====================

# (ALL_DELEGATABLE_PERMISSIONS & migrate_staff_permissions_and_requests defined above)

def check_staff_permission(user_id, perm_key):
    """Returns True if user_id is super_admin OR has perm_key granted."""
    if not user_id:
        return False
    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        if not row:
            cur.close()
            return False
        role = (row.get('role') or '').lower().strip()
        if role in ['super_admin', 'superadmin']:
            cur.close()
            return True
        cur.execute("SELECT is_granted FROM staff_permissions WHERE staff_id = %s AND permission_key = %s", (user_id, perm_key))
        perm = cur.fetchone()
        cur.close()
        return bool(perm and perm.get('is_granted'))
    except Exception as e:
        print(f"[check_staff_permission] error: {e}")
        return False

@app.route('/admin/permissions', methods=['GET'])
@app.route('/api/admin/permissions', methods=['GET'])
def get_staff_permissions():
    """Returns permissions dictionary for a given staff_id or requester."""
    staff_id = request.args.get('staff_id')
    requester_id = request.args.get('requester_id') or staff_id
    target_id = staff_id or requester_id

    if not target_id:
        return jsonify({"error": "Missing user id"}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, role FROM users WHERE id = %s", (target_id,))
        user_row = cur.fetchone()
        if not user_row:
            cur.close()
            return jsonify({"error": "User not found"}), 404

        role = (user_row.get('role') or '').lower().strip()
        is_super = role in ['super_admin', 'superadmin']

        cur.execute("SELECT permission_key, is_granted FROM staff_permissions WHERE staff_id = %s", (target_id,))
        granted_rows = cur.fetchall()
        cur.close()

        granted_map = {r['permission_key']: bool(r['is_granted']) for r in granted_rows}

        permissions = {}
        for p_key, meta in ALL_DELEGATABLE_PERMISSIONS.items():
            permissions[p_key] = {
                'key': p_key,
                'label': meta['label'],
                'desc': meta['desc'],
                'granted': True if is_super else granted_map.get(p_key, False)
            }

        return jsonify({
            "staff_id": int(target_id),
            "is_super_admin": is_super,
            "permissions": permissions
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/admin/permissions/grant', methods=['POST'])
@app.route('/api/admin/permissions/grant', methods=['POST'])
def grant_staff_permission():
    """Super Admin endpoint to grant or revoke a permission for a staff member."""
    data = request.get_json(silent=True) or {}
    requester_id = data.get('requester_id')
    staff_id = data.get('staff_id')
    permission_key = data.get('permission_key')
    is_granted = bool(data.get('is_granted', True))

    if not requester_id or not staff_id or not permission_key:
        return jsonify({"error": "requester_id, staff_id, and permission_key are required"}), 400

    if permission_key not in ALL_DELEGATABLE_PERMISSIONS:
        return jsonify({"error": f"Invalid permission key: {permission_key}"}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (requester_id,))
        req_row = cur.fetchone()
        if not req_row or req_row['role'] not in ['super_admin', 'superadmin']:
            cur.close()
            return jsonify({"error": "Unauthorized: Super Admin access required"}), 403

        cur.execute("""
            INSERT INTO staff_permissions (staff_id, permission_key, is_granted, granted_by, updated_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (staff_id, permission_key)
            DO UPDATE SET is_granted = EXCLUDED.is_granted, granted_by = EXCLUDED.granted_by, updated_at = NOW()
        """, (staff_id, permission_key, is_granted, requester_id))

        label = ALL_DELEGATABLE_PERMISSIONS[permission_key]['label']
        action_text = "granted" if is_granted else "revoked"

        try:
            cur.execute("""
                INSERT INTO notifications (user_id, title, message, type, is_read, created_at)
                VALUES (%s, %s, %s, %s, FALSE, NOW())
            """, (staff_id, "Access Permission Updated", f"Your control access for '{label}' has been {action_text} by Super Admin.", "permission"))
        except Exception:
            pass

        commit_db()
        cur.close()
        return jsonify({
            "message": f"Permission '{label}' {action_text} successfully",
            "staff_id": staff_id,
            "permission_key": permission_key,
            "is_granted": is_granted
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/admin/permissions/request', methods=['POST'])
@app.route('/api/admin/permissions/request', methods=['POST'])
def request_staff_permission():
    """Staff Admin endpoint to submit an access request to Super Admin."""
    data = request.get_json(silent=True) or {}
    staff_id = data.get('staff_id')
    permission_key = data.get('permission_key')
    reason = (data.get('reason') or '').strip()

    if not staff_id or not permission_key:
        return jsonify({"error": "staff_id and permission_key are required"}), 400

    if permission_key not in ALL_DELEGATABLE_PERMISSIONS:
        return jsonify({"error": f"Invalid permission key: {permission_key}"}), 400

    perm_label = ALL_DELEGATABLE_PERMISSIONS[permission_key]['label']

    try:
        cur = get_cursor()
        cur.execute("SELECT id, full_name, email, role FROM users WHERE id = %s", (staff_id,))
        staff_row = cur.fetchone()
        if not staff_row:
            cur.close()
            return jsonify({"error": "Staff account not found"}), 404

        staff_name = staff_row['full_name'] or 'Staff'
        staff_email = staff_row['email'] or ''

        cur.execute("""
            SELECT id FROM permission_requests 
            WHERE staff_id = %s AND permission_key = %s AND status = 'pending'
        """, (staff_id, permission_key))
        existing_pending = cur.fetchone()
        if existing_pending:
            cur.close()
            return jsonify({"message": "You already have a pending request for this control.", "already_pending": True}), 200

        cur.execute("""
            INSERT INTO permission_requests (staff_id, staff_name, staff_email, permission_key, permission_label, reason, status, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'pending', NOW())
            RETURNING id
        """, (staff_id, staff_name, staff_email, permission_key, perm_label, reason))
        new_req = cur.fetchone()

        try:
            cur.execute("SELECT id FROM users WHERE role IN ('super_admin', 'superadmin')")
            super_admins = cur.fetchall()
            for sa in super_admins:
                cur.execute("""
                    INSERT INTO notifications (user_id, title, message, type, is_read, created_at)
                    VALUES (%s, %s, %s, %s, FALSE, NOW())
                """, (sa['id'], "New Staff Access Request", f"{staff_name} requested control access for '{perm_label}'. Reason: {reason or 'None provided'}", "permission_request"))
        except Exception:
            pass

        commit_db()
        cur.close()
        return jsonify({
            "message": f"Access request for '{perm_label}' submitted to Super Admin",
            "request_id": new_req['id']
        }), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/admin/permissions/requests', methods=['GET'])
@app.route('/api/admin/permissions/requests', methods=['GET'])
def list_permission_requests():
    """List permission requests. Super Admins see all requests. Staff see their own requests."""
    user_id = request.args.get('user_id')
    status = request.args.get('status')

    if not user_id:
        return jsonify({"error": "Missing user_id"}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (user_id,))
        user_row = cur.fetchone()
        if not user_row:
            cur.close()
            return jsonify({"error": "User not found"}), 404

        is_super = (user_row['role'] or '').lower().strip() in ['super_admin', 'superadmin']

        query = "SELECT id, staff_id, staff_name, staff_email, permission_key, permission_label, reason, status, reviewed_by, CAST(reviewed_at AS TEXT) as reviewed_at, CAST(created_at AS TEXT) as created_at FROM permission_requests"
        params = []
        conditions = []
        if not is_super:
            conditions.append("staff_id = %s")
            params.append(user_id)
        if status:
            conditions.append("status = %s")
            params.append(status)

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC"

        cur.execute(query, tuple(params))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return jsonify({"requests": rows, "is_super_admin": is_super}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/admin/permissions/requests/<int:req_id>/review', methods=['POST'])
@app.route('/api/admin/permissions/requests/<int:req_id>/review', methods=['POST'])
def review_permission_request(req_id):
    """Super Admin reviews (approves or rejects) an access request."""
    data = request.get_json(silent=True) or {}
    requester_id = data.get('requester_id')
    action = (data.get('action') or '').lower().strip()

    if not requester_id or action not in ['approve', 'reject']:
        return jsonify({"error": "requester_id and valid action ('approve' or 'reject') required"}), 400

    try:
        cur = get_cursor()
        cur.execute("SELECT role FROM users WHERE id = %s", (requester_id,))
        user_row = cur.fetchone()
        if not user_row or user_row['role'] not in ['super_admin', 'superadmin']:
            cur.close()
            return jsonify({"error": "Unauthorized: Super Admin access required"}), 403

        cur.execute("SELECT * FROM permission_requests WHERE id = %s", (req_id,))
        req_row = cur.fetchone()
        if not req_row:
            cur.close()
            return jsonify({"error": "Request not found"}), 404

        staff_id = req_row['staff_id']
        permission_key = req_row['permission_key']
        perm_label = req_row['permission_label']
        new_status = 'approved' if action == 'approve' else 'rejected'

        cur.execute("""
            UPDATE permission_requests
            SET status = %s, reviewed_by = %s, reviewed_at = NOW()
            WHERE id = %s
        """, (new_status, requester_id, req_id))

        if action == 'approve':
            cur.execute("""
                INSERT INTO staff_permissions (staff_id, permission_key, is_granted, granted_by, updated_at)
                VALUES (%s, %s, TRUE, %s, NOW())
                ON CONFLICT (staff_id, permission_key)
                DO UPDATE SET is_granted = TRUE, granted_by = EXCLUDED.granted_by, updated_at = NOW()
            """, (staff_id, permission_key, requester_id))

        try:
            status_word = "Approved" if action == 'approve' else "Rejected"
            cur.execute("""
                INSERT INTO notifications (user_id, title, message, type, is_read, created_at)
                VALUES (%s, %s, %s, %s, FALSE, NOW())
            """, (staff_id, f"Permission Request {status_word}", f"Your request for access to '{perm_label}' has been {new_status} by Super Admin.", "permission_result"))
        except Exception:
            pass

        commit_db()
        cur.close()
        return jsonify({
            "message": f"Request {new_status} successfully",
            "request_id": req_id,
            "status": new_status,
            "permission_key": permission_key
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

