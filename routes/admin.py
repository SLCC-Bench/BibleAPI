from flask import Blueprint, Response, jsonify, request
from db import get_db_connection
from datetime import date, timedelta
import bcrypt
import hmac
import hashlib
import html as html_lib
import json
import math
import os
import re
import secrets
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from threading import Condition, Lock

admin_bp = Blueprint('admin', __name__)

DEFAULT_PRICING_PHP = {
    'app_registration_price_php': 1899.0,
    'bible_translation_price_php': 199.0,
}
OPTIONAL_PREVIOUS_PRICING_KEYS = (
    'app_registration_previous_price_php',
    'bible_translation_previous_price_php',
)
_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'

_HMAC_SECRET = os.environ.get('HMAC_SECRET', 'praisehub-secret-key').encode('utf-8')

# Local desktop API runs in one process; events never carry registration data.
_registration_changes = Condition()
_registration_revision = 0
_pricing_changes = Condition()
_pricing_revision = 0
_pricing_cache = None
_pricing_cache_at = 0.0
DEFAULT_GMAIL_SENDER = 'praisehub2026@gmail.com'
DEFAULT_PAYMENT_GATEWAY_URL = 'https://script.google.com/macros/s/AKfycbxhVcvH7gEZPBxtTErnsKCPD-EljcZTHWFSYxgg9Vi6q-5ezeJV9cM-Uq3EW6XI0VZV/exec'
_SMTP_HOST = os.environ.get('SMTP_HOST', 'smtp.gmail.com')
_SMTP_PORT = int(os.environ.get('SMTP_PORT', '465') or 465)
_EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]{2,}$')
_email_send_lock = Lock()
_recent_email_sends = {}
_payment_rate_lock = Lock()
_payment_rate_hits = {}

_schema_lock = Lock()
_schema_ready = {
    'pricing': False,
    'payment_order': False,
    'created_at': False,
    'mail': False,
}


def _notify_registration_changed():
    global _registration_revision
    with _registration_changes:
        _registration_revision += 1
        _registration_changes.notify_all()


def _notify_pricing_changed(pricing=None):
    global _pricing_revision, _pricing_cache, _pricing_cache_at
    with _pricing_changes:
        if isinstance(pricing, dict):
            _pricing_cache = dict(pricing)
            _pricing_cache_at = time.monotonic()
        _pricing_revision += 1
        _pricing_changes.notify_all()


@admin_bp.route('/api/registration-codes/events', methods=['GET'])
def registration_events():
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify(error='Registration events are available locally only.'), 403

    def stream():
        with _registration_changes:
            revision = _registration_revision
        # Reconcile on connect/reconnect, including changes during disconnection.
        yield 'retry: 2000\nevent: registration-changed\ndata: {}\n\n'
        while True:
            with _registration_changes:
                changed = _registration_changes.wait_for(
                    lambda: revision != _registration_revision, timeout=25)
                revision = _registration_revision
            yield ('event: registration-changed\ndata: {}\n\n'
                   if changed else ': keep-alive\n\n')

    return Response(stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no',
    })


@admin_bp.route('/api/pricing/events', methods=['GET'])
def pricing_events():
    if request.remote_addr not in ('127.0.0.1', '::1'):
        return jsonify(error='Pricing events are available locally only.'), 403

    def stream():
        with _pricing_changes:
            revision = _pricing_revision
            payload = json.dumps(_pricing_cache or {})
        # Reconcile on connect/reconnect, including changes during disconnection.
        yield f'retry: 2000\nevent: pricing-changed\ndata: {payload}\n\n'
        while True:
            with _pricing_changes:
                changed = _pricing_changes.wait_for(
                    lambda: revision != _pricing_revision, timeout=25)
                revision = _pricing_revision
                payload = json.dumps(_pricing_cache or {})
            yield (f'event: pricing-changed\ndata: {payload}\n\n'
                   if changed else ': keep-alive\n\n')

    return Response(stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no',
    })

def normalize_device_id(device_id):
    return device_id.strip().lower()

def hash_device_id(device_id):
    normalized = normalize_device_id(device_id)
    return hmac.new(_HMAC_SECRET, normalized.encode('utf-8'), hashlib.sha256).hexdigest()

def is_hashed(value):
    """True if value is already a SHA-256 hex digest (64 lowercase hex chars)."""
    return bool(re.match(r'^[0-9a-f]{64}$', value))


class HardwareBindingConflict(ValueError):
    pass


def hash_hardware_id(hardware_id):
    return hmac.new(_HMAC_SECRET, b'praisehub:hardware:v1\0' + hardware_id.encode('ascii'), hashlib.sha256).hexdigest()


def _expired(row):
    return (row['registration_type'] == 'trial' and row['expiration_date'] is not None
            and date.today() > row['expiration_date'])


def _same_code(code, stored):
    if stored.startswith(('$2a$', '$2b$', '$2y$')):
        try:
            return bcrypt.checkpw(code.encode('utf-8'), stored.encode('utf-8'))
        except ValueError:
            return False
    return hmac.compare_digest(code.encode('utf-8'), stored.encode('utf-8'))


def _lookup_identity(cur, device_id, hardware_id):
    hashed_device = hash_device_id(device_id) if device_id else None
    hashed_hardware = hash_hardware_id(hardware_id) if hardware_id else None
    if hashed_hardware:
        cur.execute("""
            SELECT id, registration_type, expiration_date, registration_code, is_used, hardware_device_id
            FROM RegistrationCodes WHERE hardware_device_id = %s FOR UPDATE
        """, (hashed_hardware,))
        row = cur.fetchone()
        if row:
            return row, hashed_device, hashed_hardware
    row, _ = _lookup_by_device(cur, device_id) if device_id else (None, None)
    if row and hashed_hardware:
        cur.execute("""
            SELECT id, registration_type, expiration_date, registration_code, is_used, hardware_device_id, device_id
            FROM RegistrationCodes WHERE id = %s FOR UPDATE
        """, (row['id'],))
        row = cur.fetchone()
        if not row:
            return None, hashed_device, hashed_hardware
        if row['device_id'] not in (hashed_device, device_id):
            raise HardwareBindingConflict('Registration device binding changed. Retry activation.')
        if row['hardware_device_id'] and row['hardware_device_id'] != hashed_hardware:
            raise HardwareBindingConflict('Registration is bound to another physical device.')
    return row, hashed_device, hashed_hardware


def _bind_hardware(cur, row, hashed_hardware):
    if not hashed_hardware or row.get('hardware_device_id') == hashed_hardware:
        return
    cur.execute("""
        UPDATE RegistrationCodes SET hardware_device_id = %s
        WHERE id = %s AND hardware_device_id IS NULL
    """, (hashed_hardware, row['id']))
    if cur.rowcount == 0:
        cur.execute("SELECT hardware_device_id FROM RegistrationCodes WHERE id = %s FOR UPDATE", (row['id'],))
        current = cur.fetchone()
        if not current or current['hardware_device_id'] != hashed_hardware:
            raise HardwareBindingConflict('Registration hardware binding changed. Retry activation.')


def _registration_error(conn, error):
    conn.rollback()
    if isinstance(error, HardwareBindingConflict) or (error.args and error.args[0] == 1062):
        return jsonify(success=False, error='Registration is bound to another physical device.'), 409
    if error.args and error.args[0] == 1054:
        return jsonify(success=False, error='Registration requires a database migration. Run BibleAPI --init-db before using this feature.'), 503
    return jsonify(success=False, error='Registration could not be verified. Please retry.'), 500


def _can_replace_code(cur, row):
    # Older schemas keep replacement disabled until explicitly migrated.
    try:
        cur.execute("SELECT allow_code_replacement FROM RegistrationCodes WHERE id = %s FOR UPDATE", (row['id'],))
        permission = cur.fetchone()
        return bool(permission and permission.get('allow_code_replacement'))
    except Exception as error:
        if error.args and error.args[0] == 1054:
            return False
        raise


def _lookup_by_device(cur, device_id):
    """
    Look up a RegistrationCodes row by device_id.
    Tries the hashed value first; falls back to plain-text for existing
    unencrypted records and migrates them on the way.
    Returns (row, hashed_device_id).
    """
    hashed = hash_device_id(device_id)

    cur.execute("""
        SELECT id, registration_type, expiration_date, registration_code, is_used
        FROM RegistrationCodes WHERE device_id = %s
    """, (hashed,))
    row = cur.fetchone()
    if row:
        return row, hashed

    # Backward compat: check plain-text device_id (pre-encryption records)
    if not is_hashed(device_id):
        cur.execute("""
            SELECT id, registration_type, expiration_date, registration_code, is_used
            FROM RegistrationCodes WHERE device_id = %s
        """, (device_id,))
        row = cur.fetchone()
        if row:
            # Migrate plain-text device_id to hashed
            cur.execute("UPDATE RegistrationCodes SET device_id = %s WHERE id = %s",
                        (hashed, row['id']))
        return row, hashed

    return None, hashed


def _ensure_created_at_column(cur, conn):
    if _schema_ready['created_at']:
        return
    with _schema_lock:
        if _schema_ready['created_at']:
            return
        try:
            cur.execute("ALTER TABLE RegistrationCodes ADD COLUMN created_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP")
            conn.commit()
        except Exception as error:
            if not error.args or error.args[0] != 1060:
                conn.rollback()
                return
        _schema_ready['created_at'] = True


def _format_timestamp(val):
    if not val:
        return None
    if hasattr(val, 'strftime'):
        return val.strftime('%Y-%m-%dT%H:%M:%SZ')
    return str(val)


@admin_bp.route('/api/registration-codes', methods=['GET'])
def get_registration_codes():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_created_at_column(cur, conn)
            cur.execute("""
                SELECT id, registration_code, registration_type,
                       trial_days, expiration_date, is_used, device_id,
                       hardware_device_id, allow_code_replacement, created_at
                FROM RegistrationCodes
                ORDER BY id DESC
            """)
            rows = cur.fetchall()
        for row in rows:
            if row.get('expiration_date'):
                row['expiration_date'] = str(row['expiration_date'])
            row['created_at'] = _format_timestamp(row.get('created_at'))
        return jsonify(codes=rows)
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes', methods=['POST'])
def create_registration_code():
    data = request.json or {}
    code = (data.get('registration_code') or '').strip()
    reg_type = data.get('registration_type', '')
    trial_days = data.get('trial_days')

    if not code:
        return jsonify(success=False, error='Registration code is required.'), 400
    if reg_type not in ('trial', 'permanent'):
        return jsonify(success=False, error='Type must be trial or permanent.'), 400
    if reg_type == 'trial' and not trial_days:
        return jsonify(success=False, error='Trial duration is required.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_created_at_column(cur, conn)
            cur.execute("""
                INSERT INTO RegistrationCodes (registration_code, registration_type, trial_days)
                VALUES (%s, %s, %s)
            """, (code, reg_type, int(trial_days) if trial_days else None))
        conn.commit()
        _notify_registration_changed()
        return jsonify(success=True)
    except Exception as e:
        conn.rollback()
        if 'Duplicate' in str(e) or '1062' in str(e):
            return jsonify(success=False, error='That code already exists.'), 409
        return jsonify(success=False, error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/<int:code_id>/expire', methods=['POST'])
def expire_registration_code(code_id):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, registration_type, is_used, expiration_date
                FROM RegistrationCodes WHERE id = %s
            """, (code_id,))
            row = cur.fetchone()

        if not row:
            return jsonify(success=False, error='Registration code not found.'), 404
        if not row['is_used']:
            return jsonify(success=False, error='Code has not been activated yet.'), 400
        if row['registration_type'] == 'permanent':
            return jsonify(success=False, error='Permanent codes cannot be expired.'), 400
        if row['expiration_date'] and date.today() > row['expiration_date']:
            return jsonify(success=False, error='Code is already expired.'), 400

        yesterday = date.today() - timedelta(days=1)
        with conn.cursor() as cur:
            cur.execute("UPDATE RegistrationCodes SET expiration_date = %s WHERE id = %s",
                        (yesterday, code_id))
        conn.commit()
        _notify_registration_changed()
        return jsonify(success=True, expiration_date=str(yesterday))
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/<int:code_id>/replacement', methods=['POST'])
def allow_registration_replacement(code_id):
    allowed = (request.json or {}).get('allowed')
    if not isinstance(allowed, bool):
        return jsonify(success=False, error='allowed must be true or false.'), 400
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT is_used, device_id, hardware_device_id FROM RegistrationCodes WHERE id = %s FOR UPDATE", (code_id,))
            row = cur.fetchone()
            if not row:
                return jsonify(success=False, error='Registration code not found.'), 404
            if not row['is_used'] or not (row['device_id'] or row['hardware_device_id']):
                return jsonify(success=False, error='Only a device-bound registration can allow another code.'), 400
            cur.execute("UPDATE RegistrationCodes SET allow_code_replacement = %s WHERE id = %s", (allowed, code_id))
        conn.commit()
        _notify_registration_changed()
        return jsonify(success=True, allow_code_replacement=allowed)
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/<int:code_id>', methods=['DELETE'])
def delete_registration_code(code_id):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM RegistrationCodes WHERE id = %s", (code_id,))
            if not cur.fetchone():
                return jsonify(success=False, error='Registration code not found.'), 404
            cur.execute("DELETE FROM RegistrationCodes WHERE id = %s", (code_id,))
        conn.commit()
        _notify_registration_changed()
        return jsonify(success=True)
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/check', methods=['POST'])
def check_registration():
    data = request.json or {}
    device_id = (data.get('device_id') or '').strip()
    hardware_id = data.get('hardware_id') or ''
    if not isinstance(hardware_id, str) or (hardware_id and not re.fullmatch(r'[0-9a-fA-F]{64}', hardware_id)):
        return jsonify(success=False, error='hardware_id must be a SHA-256 identity.'), 400
    hardware_id = hardware_id.lower()

    if not device_id and not hardware_id:
        return jsonify(success=False, error='A device identity is required.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            row, _, hashed_hardware = _lookup_identity(cur, device_id, hardware_id)
            allow_replacement = False
            if row and row['is_used'] and not _expired(row):
                _bind_hardware(cur, row, hashed_hardware)
                allow_replacement = _can_replace_code(cur, row)
            conn.commit()  # persist any migration update

        if not row or not row['is_used']:
            return jsonify(registered=False)

        expiration_date = str(row['expiration_date']) if row['expiration_date'] else None
        is_expired = _expired(row)

        return jsonify(
            registered=True,
            allow_code_replacement=allow_replacement,
            registration_type=row['registration_type'],
            expiration_date=expiration_date,
            is_expired=is_expired
        )
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/redeem', methods=['POST'])
def redeem_registration_code():
    data = request.json or {}
    code = (data.get('registration_code') or '').strip()
    device_id = (data.get('device_id') or '').strip()
    hardware_id = data.get('hardware_id') or ''
    if not isinstance(hardware_id, str) or (hardware_id and not re.fullmatch(r'[0-9a-fA-F]{64}', hardware_id)):
        return jsonify(success=False, error='hardware_id must be a SHA-256 identity.'), 400
    hardware_id = hardware_id.lower()

    if not code:
        return jsonify(success=False, error='registration_code is required.'), 400
    if not device_id and not hardware_id:
        return jsonify(success=False, error='A device identity is required.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            existing, hashed_device, hashed_hardware = _lookup_identity(cur, device_id, hardware_id)
            allow_replacement = False
            if existing:
                is_expired_trial = _expired(existing)
                if existing['is_used'] and _same_code(code, existing['registration_code']):
                    if is_expired_trial:
                        return jsonify(success=False, error='Registration code has expired.'), 403
                    _bind_hardware(cur, existing, hashed_hardware)
                    conn.commit()  # Persist any legacy device-ID migration.
                    return jsonify(
                        success=True,
                        registration_type=existing['registration_type'],
                        expiration_date=str(existing['expiration_date']) if existing['expiration_date'] else None
                    )
                allow_replacement = _can_replace_code(cur, existing)
                if not is_expired_trial and not allow_replacement:
                    return jsonify(success=False, error='This device already has an active registration.'), 409

            cur.execute("""
                SELECT id, registration_type, trial_days, is_used
                FROM RegistrationCodes
                WHERE registration_code = %s FOR UPDATE
            """, (code,))
            row = cur.fetchone()

        if not row:
            return jsonify(success=False, error='Invalid registration code.'), 404
        if row['is_used']:
            return jsonify(success=False, error='Registration code has already been used.'), 409

        expiration_date = None
        if row['registration_type'] == 'trial':
            days = row['trial_days'] or 7
            expiration_date = date.today() + timedelta(days=days)

        with conn.cursor() as cur:
            if existing:
                if allow_replacement:
                    cur.execute("UPDATE RegistrationCodes SET allow_code_replacement = 0 WHERE id = %s", (existing['id'],))
                # Old clients can renew an expired trial without losing its hardware link.
                if not hashed_hardware:
                    try:
                        cur.execute("SELECT hardware_device_id FROM RegistrationCodes WHERE id = %s FOR UPDATE", (existing['id'],))
                        hashed_hardware = cur.fetchone()['hardware_device_id']
                    except Exception as error:
                        if not error.args or error.args[0] != 1054:
                            raise
                if hashed_hardware:
                    cur.execute("UPDATE RegistrationCodes SET device_id = NULL, hardware_device_id = NULL WHERE id = %s", (existing['id'],))
                else:
                    cur.execute("UPDATE RegistrationCodes SET device_id = NULL WHERE id = %s", (existing['id'],))
            cur.execute("""
                UPDATE RegistrationCodes
                SET is_used = 1, expiration_date = %s, device_id = %s
                WHERE id = %s AND is_used = 0
            """, (expiration_date, hashed_device, row['id']))
            if cur.rowcount != 1:
                raise HardwareBindingConflict('Registration was activated concurrently.')
            _bind_hardware(cur, row, hashed_hardware)
        conn.commit()

        _notify_registration_changed()
        return jsonify(
            success=True,
            registration_type=row['registration_type'],
            expiration_date=str(expiration_date) if expiration_date else None
        )
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()


def _ensure_pricing_settings(cur, conn):
    if _schema_ready['pricing']:
        return
    with _schema_lock:
        if _schema_ready['pricing']:
            return
        cur.execute("""
            CREATE TABLE IF NOT EXISTS PricingSettings (
                setting_key VARCHAR(64) NOT NULL PRIMARY KEY,
                amount_php  DECIMAL(10,2) NOT NULL,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        cur.execute("""
            INSERT IGNORE INTO PricingSettings (setting_key, amount_php)
            VALUES ('app_registration_price_php', %s),
                   ('bible_translation_price_php', %s)
        """, (DEFAULT_PRICING_PHP['app_registration_price_php'], DEFAULT_PRICING_PHP['bible_translation_price_php']))
        conn.commit()
        _schema_ready['pricing'] = True


def _ensure_payment_order_column(cur, conn):
    if _schema_ready['payment_order']:
        return
    with _schema_lock:
        if _schema_ready['payment_order']:
            return
        try:
            cur.execute("ALTER TABLE RegistrationCodes ADD COLUMN payment_order_id VARCHAR(64) NULL")
            conn.commit()
        except Exception as error:
            if not error.args or error.args[0] != 1060:
                conn.rollback()
                return
        try:
            cur.execute("ALTER TABLE RegistrationCodes ADD UNIQUE KEY uq_payment_order_id (payment_order_id)")
            conn.commit()
        except Exception as error:
            if not error.args or error.args[0] != 1061:
                conn.rollback()
                return
        _schema_ready['payment_order'] = True


def _read_pricing(cur, conn):
    _ensure_pricing_settings(cur, conn)
    cur.execute("SELECT setting_key, amount_php FROM PricingSettings")
    out = dict(DEFAULT_PRICING_PHP)
    for key in OPTIONAL_PREVIOUS_PRICING_KEYS:
        out[key] = None
    for row in cur.fetchall() or []:
        key = row.get('setting_key')
        if key in out:
            try:
                val = float(row['amount_php'])
                if key in OPTIONAL_PREVIOUS_PRICING_KEYS and val < 1:
                    out[key] = None
                else:
                    out[key] = val
            except (TypeError, ValueError):
                pass
    return out


def _pricing_response_payload(pricing):
    return {
        'app_registration_price_php': pricing['app_registration_price_php'],
        'bible_translation_price_php': pricing['bible_translation_price_php'],
        'app_registration_previous_price_php': pricing.get('app_registration_previous_price_php'),
        'bible_translation_previous_price_php': pricing.get('bible_translation_previous_price_php'),
        'currency': 'PHP',
    }


def _generate_registration_code():
    groups = [''.join(secrets.choice(_CODE_ALPHABET) for _ in range(5)) for _ in range(4)]
    return '-'.join(groups)


@admin_bp.route('/api/pricing', methods=['GET'])
def get_pricing():
    global _pricing_cache, _pricing_cache_at
    if request.args.get('fresh') != '1':
        with _pricing_changes:
            if _pricing_cache and (time.monotonic() - _pricing_cache_at) < 30.0:
                cached = dict(_pricing_cache)
                return jsonify(**_pricing_response_payload(cached))
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            pricing = _read_pricing(cur, conn)
        with _pricing_changes:
            _pricing_cache = dict(pricing)
            _pricing_cache_at = time.monotonic()
        return jsonify(**_pricing_response_payload(pricing))
    except Exception as e:
        conn.rollback()
        return jsonify(error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/pricing', methods=['PUT'])
def update_pricing():
    data = request.json or {}
    updates = {}
    deletes = []
    for key in DEFAULT_PRICING_PHP:
        if key in data:
            try:
                val = round(float(data[key]), 2)
            except (TypeError, ValueError):
                return jsonify(success=False, error=f'{key} must be a valid number.'), 400
            if val < 1 or val > 1000000:
                return jsonify(success=False, error=f'{key} must be between 1 and 1,000,000 PHP.'), 400
            updates[key] = val

    for key in OPTIONAL_PREVIOUS_PRICING_KEYS:
        if key in data:
            raw = data[key]
            if raw is None or raw == '' or str(raw).strip() == '':
                deletes.append(key)
                continue
            try:
                val = round(float(raw), 2)
            except (TypeError, ValueError):
                return jsonify(success=False, error=f'{key} must be a valid number or empty.'), 400
            if val == 0:
                deletes.append(key)
                continue
            if val < 1 or val > 1000000:
                return jsonify(success=False, error=f'{key} must be empty or between 1 and 1,000,000 PHP.'), 400
            updates[key] = val

    if not updates and not deletes:
        return jsonify(success=False, error='Provide pricing fields to update.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_pricing_settings(cur, conn)
            for key, val in updates.items():
                cur.execute("""
                    INSERT INTO PricingSettings (setting_key, amount_php)
                    VALUES (%s, %s)
                    ON DUPLICATE KEY UPDATE amount_php = VALUES(amount_php)
                """, (key, val))
            for key in deletes:
                cur.execute("DELETE FROM PricingSettings WHERE setting_key = %s", (key,))
            conn.commit()
            pricing = _read_pricing(cur, conn)
        _notify_pricing_changed(pricing)
        return jsonify(success=True, **_pricing_response_payload(pricing))
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        conn.close()


def _check_rate_limit(bucket, max_hits, window_sec=60.0):
    now = time.monotonic()
    key = f"{bucket}:{request.remote_addr or 'local'}"
    with _payment_rate_lock:
        hits = [ts for ts in _payment_rate_hits.get(key, ()) if now - ts < window_sec]
        if len(hits) >= max_hits:
            _payment_rate_hits[key] = hits
            return False
        hits.append(now)
        _payment_rate_hits[key] = hits
        return True


def _get_payment_gateway_url():
    url = (os.environ.get('PAYMENT_GATEWAY_URL') or DEFAULT_PAYMENT_GATEWAY_URL or '').strip()
    if not url:
        return ''
    if url.startswith('https://'):
        return url
    # Only allow plain HTTP on explicit loopback env override (for local tests).
    if os.environ.get('PAYMENT_GATEWAY_URL') and url.startswith(('http://127.0.0.1', 'http://localhost')):
        return url
    return ''


def _verify_paid_registration_order(order_id, device_id, hardware_id, required_price_php):
    """Server-side verification against the Google Apps Script payment gateway.

    Prevents unverified free code minting and client-side basePrice tampering.
    """
    gateway_url = _get_payment_gateway_url()
    if not gateway_url:
        return False, 'Payment gateway is not configured.', 503

    payload = json.dumps({
        'action': 'check_order',
        'orderId': order_id,
        'deviceId': device_id,
        'hardwareId': hardware_id,
    }).encode('utf-8')
    req = urllib.request.Request(
        gateway_url,
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'Praisehub-BibleAPI/1.0',
        },
        method='POST',
    )
    ssl_ctx = None
    if gateway_url.startswith('https://'):
        try:
            import certifi
            ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ssl_ctx = ssl.create_default_context()

    try:
        with urllib.request.urlopen(req, timeout=12, context=ssl_ctx) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f'Could not reach payment gateway to verify order ({exc}).', 503

    try:
        data = json.loads(raw)
    except ValueError:
        return False, 'Payment gateway returned an invalid response.', 503

    if not isinstance(data, dict) or not data.get('ok'):
        return False, str((data or {}).get('error') or 'Payment order could not be verified.'), 402
    if data.get('paid') is not True:
        return False, 'Payment has not been verified yet.', 402
    if str(data.get('orderId') or '').strip() != order_id:
        return False, 'Payment order mismatch.', 402
    is_reg = (
        data.get('orderType') == 'app_registration'
        or str(data.get('translation') or '').strip() == '__APP_REGISTRATION__'
    )
    if not is_reg:
        return False, 'Order is not an app registration purchase.', 402

    verified_by = str(data.get('verifiedBy') or '').strip().lower()
    if verified_by != 'manual_sheet_approve':
        try:
            paid_amount = float(data.get('amount') or 0)
            min_required = float(math.floor(max(1.0, float(required_price_php or DEFAULT_PRICING_PHP['app_registration_price_php']))))
        except (TypeError, ValueError):
            return False, 'Invalid payment amount.', 402
        if paid_amount < min_required:
            return False, f'Paid amount (PHP {paid_amount:.2f}) is below the required registration fee (PHP {min_required:.0f}).', 402

    return True, None, 200


@admin_bp.route('/api/registration-codes/purchase-activate', methods=['POST'])
def purchase_activate_registration():
    """Issue a permanent, unused registration code for a verified GoTyme payment order.

    The code is returned to the buyer for manual entry/backup rather than auto-binding the device.
    """
    if not _check_rate_limit('purchase_activate', 60):
        return jsonify(success=False, error='Too many requests. Please wait a minute and try again.'), 429

    data = request.json or {}
    order_id = (data.get('order_id') or '').strip()
    device_id = (data.get('device_id') or '').strip()
    hardware_id = data.get('hardware_id') or ''

    if not order_id or len(order_id) > 64 or not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', order_id):
        return jsonify(success=False, error='Valid order_id is required.'), 400
    if not isinstance(hardware_id, str) or (hardware_id and not re.fullmatch(r'[0-9a-fA-F]{64}', hardware_id)):
        return jsonify(success=False, error='hardware_id must be a SHA-256 identity.'), 400
    hardware_id = hardware_id.lower()
    if not device_id and not hardware_id:
        return jsonify(success=False, error='A device identity is required.'), 400

    hashed_device = hash_device_id(device_id) if device_id else None
    hashed_hardware = hash_hardware_id(hardware_id) if hardware_id else None

    def _reply_existing_order(by_order):
        if by_order.get('is_used'):
            same_hw = hashed_hardware and by_order.get('hardware_device_id') == hashed_hardware
            same_dev = hashed_device and by_order.get('device_id') in (hashed_device, device_id)
            if not (same_hw or same_dev):
                return jsonify(success=False, error='Order code was already activated on another device.'), 409
        return jsonify(
            success=True,
            registration_code=by_order['registration_code'],
            registration_type=by_order['registration_type'],
            expiration_date=str(by_order['expiration_date']) if by_order.get('expiration_date') else None,
            auto_activated=False,
        )

    # Phase 1: fast DB lookup for idempotent replay + live required price (release DB conn before external HTTP).
    required_price_php = None
    with _pricing_changes:
        if _pricing_cache and (time.monotonic() - _pricing_cache_at) < 30.0:
            required_price_php = _pricing_cache.get('app_registration_price_php')

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_payment_order_column(cur, conn)
            _ensure_created_at_column(cur, conn)
            cur.execute("""
                SELECT id, registration_code, registration_type, expiration_date,
                       is_used, device_id, hardware_device_id
                FROM RegistrationCodes
                WHERE payment_order_id = %s
            """, (order_id,))
            by_order = cur.fetchone()
            if by_order:
                conn.commit()
                return _reply_existing_order(by_order)
            if required_price_php is None:
                pricing = _read_pricing(cur, conn)
                required_price_php = pricing.get('app_registration_price_php', DEFAULT_PRICING_PHP['app_registration_price_php'])
        conn.commit()
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()

    # Phase 2: server-side verification with the GoTyme Google Apps Script gateway.
    verified, verify_err, verify_status = _verify_paid_registration_order(
        order_id, device_id, hardware_id, required_price_php
    )
    if not verified:
        return jsonify(success=False, error=verify_err), verify_status

    # Phase 3: issue permanent unused registration code (with duplicate-order race handling).
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            def _fetch_by_order():
                cur.execute("""
                    SELECT id, registration_code, registration_type, expiration_date,
                           is_used, device_id, hardware_device_id
                    FROM RegistrationCodes
                    WHERE payment_order_id = %s
                """, (order_id,))
                return cur.fetchone()

            by_order = _fetch_by_order()
            if by_order:
                conn.commit()
                return _reply_existing_order(by_order)

            # If this device is currently on an active trial, allow replacing it once the user enters their paid code.
            existing, _, _ = _lookup_identity(cur, device_id, hardware_id)
            if existing and existing.get('is_used') and existing.get('registration_type') == 'trial' and not _expired(existing):
                try:
                    cur.execute("UPDATE RegistrationCodes SET allow_code_replacement = 1 WHERE id = %s", (existing['id'],))
                except Exception:
                    pass

            code = None
            for _ in range(10):
                candidate = _generate_registration_code()
                try:
                    cur.execute("""
                        INSERT INTO RegistrationCodes (
                            registration_code, registration_type, trial_days, expiration_date,
                            is_used, device_id, hardware_device_id, payment_order_id
                        ) VALUES (%s, 'permanent', NULL, NULL, 0, NULL, NULL, %s)
                    """, (candidate, order_id))
                    code = candidate
                    break
                except Exception as dup_err:
                    err_code = dup_err.args[0] if dup_err.args else None
                    if err_code == 1062 or 'Duplicate' in str(dup_err):
                        conn.rollback()
                        raced = _fetch_by_order()
                        if raced:
                            return _reply_existing_order(raced)
                        continue
                    raise

            if not code:
                conn.rollback()
                return jsonify(success=False, error='Could not generate a unique registration code.'), 500
        conn.commit()
        _notify_registration_changed()
        return jsonify(
            success=True,
            registration_code=code,
            registration_type='permanent',
            expiration_date=None,
            auto_activated=False,
        )
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/start-trial', methods=['POST'])
def start_trial_registration():
    """Generate and immediately bind a one-time 30-day trial code for this device."""
    if not _check_rate_limit('start_trial', 10):
        return jsonify(success=False, error='Too many trial requests. Please wait a minute and try again.'), 429

    data = request.json or {}
    device_id = (data.get('device_id') or '').strip()
    hardware_id = data.get('hardware_id') or ''

    if not isinstance(hardware_id, str) or (hardware_id and not re.fullmatch(r'[0-9a-fA-F]{64}', hardware_id)):
        return jsonify(success=False, error='hardware_id must be a SHA-256 identity.'), 400
    hardware_id = hardware_id.lower()
    if not device_id and not hardware_id:
        return jsonify(success=False, error='A device identity is required.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_created_at_column(cur, conn)
            existing, hashed_device, hashed_hardware = _lookup_identity(cur, device_id, hardware_id)
            if existing:
                if existing['is_used'] and not _expired(existing):
                    if existing['registration_type'] == 'permanent':
                        conn.rollback()
                        return jsonify(success=False, error='This device already has a permanent registration.'), 409
                    _bind_hardware(cur, existing, hashed_hardware)
                    conn.commit()
                    return jsonify(
                        success=True,
                        already_active=True,
                        registration_code=existing['registration_code'],
                        registration_type=existing['registration_type'],
                        trial_days=existing.get('trial_days') or 30,
                        expiration_date=str(existing['expiration_date']) if existing.get('expiration_date') else None,
                    )
                if existing['is_used'] and _expired(existing):
                    conn.rollback()
                    return jsonify(
                        success=False,
                        error='This device has already used its 30-day free trial. Enter a registration code or buy a permanent license.',
                    ), 409

            code = None
            for _ in range(10):
                candidate = _generate_registration_code()
                cur.execute("SELECT id FROM RegistrationCodes WHERE registration_code = %s", (candidate,))
                if not cur.fetchone():
                    code = candidate
                    break
            if not code:
                conn.rollback()
                return jsonify(success=False, error='Could not generate a unique trial code.'), 500

            expiration_date = date.today() + timedelta(days=30)
            cur.execute("""
                INSERT INTO RegistrationCodes (
                    registration_code, registration_type, trial_days, expiration_date,
                    is_used, device_id
                ) VALUES (%s, 'trial', 30, %s, 1, %s)
            """, (code, expiration_date, hashed_device))
            row_id = cur.lastrowid
            _bind_hardware(cur, {'id': row_id, 'hardware_device_id': None}, hashed_hardware)
        conn.commit()
        _notify_registration_changed()
        return jsonify(
            success=True,
            registration_code=code,
            registration_type='trial',
            trial_days=30,
            expiration_date=str(expiration_date),
        )
    except Exception as error:
        return _registration_error(conn, error)
    finally:
        conn.close()


def _normalize_email(raw):
    email = str(raw or '').strip().lower()
    if not email or len(email) > 160 or not _EMAIL_RE.fullmatch(email):
        return ''
    return email


def _ensure_mail_settings(cur, conn):
    if _schema_ready['mail']:
        return
    with _schema_lock:
        if _schema_ready['mail']:
            return
        cur.execute("""
            CREATE TABLE IF NOT EXISTS MailSettings (
                setting_key   VARCHAR(64) NOT NULL PRIMARY KEY,
                setting_value TEXT NOT NULL,
                updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        _schema_ready['mail'] = True


def _read_mail_settings(cur, conn):
    _ensure_mail_settings(cur, conn)
    cur.execute("SELECT setting_key, setting_value FROM MailSettings")
    stored = {row['setting_key']: str(row.get('setting_value') or '').strip() for row in (cur.fetchall() or [])}
    sender_email = (
        _normalize_email(os.environ.get('GMAIL_SENDER_EMAIL'))
        or _normalize_email(stored.get('sender_email'))
        or DEFAULT_GMAIL_SENDER
    )
    app_password = (
        str(os.environ.get('GMAIL_APP_PASSWORD') or os.environ.get('SMTP_APP_PASSWORD') or '').replace(' ', '').strip()
        or stored.get('gmail_app_password', '').replace(' ', '').strip()
    )
    return {
        'sender_email': sender_email,
        'app_password': app_password,
        'smtp_configured': bool(app_password),
        'daily_limit': 500,
    }


def _send_gmail_smtp(sender_email, app_password, recipient, registration_code, order_id):
    msg = EmailMessage()
    msg['Subject'] = 'Your Praisehub Permanent Registration Code'
    msg['From'] = f'Praisehub <{sender_email}>'
    msg['To'] = recipient
    msg['Reply-To'] = sender_email

    plain_body = '\n'.join([
        'Thank you for purchasing Praisehub!',
        '',
        'Your permanent registration code:',
        f'  {registration_code}',
        '',
        'License Type : Permanent (One-time payment)',
        f'Order ID     : {order_id}',
        '',
        'How to activate:',
        '1. Open Praisehub and paste this code into the Registration Code field.',
        '2. Click Activate.',
        '',
        'Keep this email safe as your backup. If you ever reinstall Praisehub on this same device, you can reuse this exact registration code to restore your permanent license.',
        '',
        f'— Praisehub ({sender_email})',
    ])
    html_body = ''.join([
        '<div style="font-family:Segoe UI,Arial,sans-serif;max-width:560px;margin:0 auto;color:#222;line-height:1.55;">',
        '<h2 style="margin:0 0 8px;color:#504B38;">Praisehub Permanent Registration Code</h2>',
        '<p style="margin:0 0 16px;">Thank you for purchasing Praisehub! Here is your permanent registration code backup:</p>',
        '<div style="background:#F6F4EC;border:1.5px solid #B9B28A;border-radius:10px;padding:16px 20px;text-align:center;margin:16px 0;">',
        '<div style="font-size:12px;text-transform:uppercase;letter-spacing:0.08em;color:#666;margin-bottom:6px;">Registration Code</div>',
        f'<div style="font-family:Consolas,monospace;font-size:22px;font-weight:700;letter-spacing:0.08em;color:#202329;">{html_lib.escape(registration_code)}</div>',
        '</div>',
        f'<p style="margin:0 0 12px;font-size:14px;"><strong>License Type:</strong> Permanent (One-time)<br><strong>Order ID:</strong> {html_lib.escape(order_id)}</p>',
        '<p style="margin:0 0 12px;font-size:14px;"><strong>How to activate:</strong> Open Praisehub, paste the code above into the Registration Code field, and click <strong>Activate</strong>.</p>',
        '<p style="margin:0;padding:12px 14px;background:#FFF8E1;border:1px solid #F0D58C;border-radius:8px;font-size:13px;"><strong>Keep this email safe:</strong> If you ever reinstall Praisehub on this same device, you can reuse this exact code to restore your permanent license.</p>',
        f'<p style="margin:18px 0 0;font-size:12px;color:#666;">Sent by Praisehub ({html_lib.escape(sender_email)})</p>',
        '</div>',
    ])
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype='html')

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(_SMTP_HOST, _SMTP_PORT, timeout=15, context=context) as server:
        server.login(sender_email, app_password)
        server.send_message(msg)


@admin_bp.route('/api/mail-settings', methods=['GET'])
def get_mail_settings():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cfg = _read_mail_settings(cur, conn)
        return jsonify(
            sender_email=cfg['sender_email'],
            smtp_configured=cfg['smtp_configured'],
            daily_limit=cfg['daily_limit'],
        )
    except Exception as e:
        conn.rollback()
        return jsonify(error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/mail-settings', methods=['PUT'])
def update_mail_settings():
    data = request.json or {}
    sender_email = _normalize_email(data.get('sender_email') or DEFAULT_GMAIL_SENDER)
    if not sender_email:
        return jsonify(success=False, error='Valid sender email is required.'), 400
    app_password = str(data.get('app_password') or '').replace(' ', '').strip()
    if app_password and len(app_password) < 8:
        return jsonify(success=False, error='Enter a valid 16-character Gmail App Password.'), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_mail_settings(cur, conn)
            cur.execute("""
                INSERT INTO MailSettings (setting_key, setting_value)
                VALUES ('sender_email', %s)
                ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
            """, (sender_email,))
            if app_password:
                cur.execute("""
                    INSERT INTO MailSettings (setting_key, setting_value)
                    VALUES ('gmail_app_password', %s)
                    ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                """, (app_password,))
            conn.commit()
            cfg = _read_mail_settings(cur, conn)
        return jsonify(
            success=True,
            sender_email=cfg['sender_email'],
            smtp_configured=cfg['smtp_configured'],
            daily_limit=cfg['daily_limit'],
        )
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, error=str(e)), 500
    finally:
        conn.close()


@admin_bp.route('/api/registration-codes/send-backup-email', methods=['POST'])
def send_registration_backup_email():
    """Gmail SMTP failover (500 emails/day free on praisehub2026@gmail.com) for paid registration codes.

    Strictly verifies that (order_id, registration_code) exists in RegistrationCodes to prevent spam abuse.
    """
    data = request.json or {}
    order_id = str(data.get('order_id') or '').strip()
    registration_code = str(data.get('registration_code') or '').strip()
    buyer_email = _normalize_email(data.get('buyer_email'))
    force_resend = bool(data.get('force_resend'))

    if not order_id or len(order_id) > 64 or not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', order_id):
        return jsonify(success=False, sent=False, error='Valid order_id is required.'), 400
    if not registration_code or len(registration_code) > 80:
        return jsonify(success=False, sent=False, error='Valid registration_code is required.'), 400
    if not buyer_email:
        return jsonify(success=False, sent=False, error='Valid buyer_email is required.'), 400

    now_mono = time.monotonic()
    with _email_send_lock:
        prev = _recent_email_sends.get(order_id)
        if prev:
            prev_at, prev_email = prev
            if not force_resend and prev_email == buyer_email:
                return jsonify(
                    success=True,
                    sent=True,
                    already_sent=True,
                    buyer_email=buyer_email,
                    provider='gmail_smtp',
                )
            if now_mono - prev_at < 60.0:
                return jsonify(
                    success=False,
                    sent=False,
                    error='Backup email was just sent. Please wait a minute before resending.',
                ), 429

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            _ensure_payment_order_column(cur, conn)
            cur.execute("""
                SELECT id, registration_code, registration_type
                FROM RegistrationCodes
                WHERE payment_order_id = %s
            """, (order_id,))
            row = cur.fetchone()
            if not row or not _same_code(registration_code, row.get('registration_code')):
                return jsonify(success=False, sent=False, error='Verified paid registration order not found.'), 404
            mail_cfg = _read_mail_settings(cur, conn)
        if not mail_cfg['smtp_configured']:
            return jsonify(
                success=False,
                sent=False,
                smtp_not_configured=True,
                error='Gmail SMTP App Password is not configured in BibleAPI.',
            ), 503

        _send_gmail_smtp(
            mail_cfg['sender_email'],
            mail_cfg['app_password'],
            buyer_email,
            row['registration_code'],
            order_id,
        )
        with _email_send_lock:
            _recent_email_sends[order_id] = (time.monotonic(), buyer_email)
        return jsonify(
            success=True,
            sent=True,
            buyer_email=buyer_email,
            sender=mail_cfg['sender_email'],
            provider='gmail_smtp',
        )
    except smtplib.SMTPAuthenticationError:
        return jsonify(
            success=False,
            sent=False,
            error='Gmail SMTP login failed. Check your 16-character App Password for praisehub2026@gmail.com.',
        ), 502
    except Exception as error:
        return jsonify(success=False, sent=False, error=str(error)), 502
    finally:
        conn.close()
