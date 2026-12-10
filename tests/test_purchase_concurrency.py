"""Concurrency and load tests for manual permanent code issuance and DDL locking."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import sys
from threading import Lock
import types
import unittest
from unittest.mock import patch

from flask import Flask


class ThreadSafePurchaseDb:
    def __init__(self):
        self.lock = Lock()
        self.rows = []
        self.trial_history = []
        self.ddl_calls = 0
        self.next_id = 1
        self.next_history_id = 1

    def connect(self):
        return _Conn(self)


class _Conn:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _Cur(self.db)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class _Cur:
    def __init__(self, db):
        self.db = db
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, sql, params=None):
        norm = ' '.join(sql.split())
        with self.db.lock:
            if norm.startswith(('ALTER TABLE', 'CREATE TABLE')):
                self.db.ddl_calls += 1
                self._one = None
                return
            if norm.startswith('SELECT') and 'FROM DeviceTrialHistory' in norm:
                if 'WHERE hardware_device_id = %s' in norm:
                    self._one = next((dict(r) for r in self.db.trial_history if r.get('hardware_device_id') == params[0]), None)
                elif 'WHERE device_id = %s' in norm:
                    self._one = next((dict(r) for r in self.db.trial_history if r.get('device_id') == params[0]), None)
                else:
                    self._all = [dict(r) for r in self.db.trial_history]
                    self._one = self._all[0] if self._all else None
                return
            if norm.startswith('INSERT INTO DeviceTrialHistory'):
                self.db.trial_history.append({
                    'id': self.db.next_history_id,
                    'hardware_device_id': params[0],
                    'device_id': params[1],
                    'trial_count': params[2],
                    'allow_re_trial': params[3],
                })
                self.db.next_history_id += 1
                return
            if norm.startswith('UPDATE DeviceTrialHistory'):
                for r in self.db.trial_history:
                    if r['id'] == params[4]:
                        r['hardware_device_id'] = params[0]
                        r['device_id'] = params[1]
                        r['trial_count'] = params[2]
                        r['allow_re_trial'] = params[3]
                return
            if norm.startswith('SELECT') and 'WHERE registration_code = %s' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('registration_code') == params[0]), None)
                return
            if norm.startswith('UPDATE RegistrationCodes SET device_id = NULL'):
                for r in self.db.rows:
                    if r['id'] == params[0]:
                        r['device_id'] = None
                        if 'hardware_device_id = NULL' in norm:
                            r['hardware_device_id'] = None
                return
            if norm.startswith('UPDATE RegistrationCodes SET hardware_device_id = %s'):
                self.rowcount = 0
                for r in self.db.rows:
                    if r['id'] == params[1] and r.get('hardware_device_id') is None:
                        r['hardware_device_id'] = params[0]
                        self.rowcount = 1
                return
            if norm.startswith('SELECT') and 'WHERE buyer_email_hash = %s' in norm:
                matched = [dict(r) for r in reversed(self.db.rows) if r.get('buyer_email_hash') == params[0]]
                self._all = matched
                self._one = matched[0] if matched else None
                return
            if norm.startswith('SELECT') and 'FROM RegistrationCodes ORDER BY id DESC' in norm:
                self._all = [dict(r) for r in reversed(self.db.rows)]
                self._one = self._all[0] if self._all else None
                return
            if norm.startswith('SELECT') and 'WHERE payment_order_id = %s' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('payment_order_id') == params[0]), None)
                return
            if norm.startswith('SELECT') and 'WHERE hardware_device_id =' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('hardware_device_id') == params[0]), None)
                return
            if norm.startswith('SELECT') and 'WHERE device_id =' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('device_id') == params[0]), None)
                return
            if norm.startswith('SELECT') and 'WHERE id = %s' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('id') == params[0]), None)
                return
            if norm.startswith('UPDATE RegistrationCodes SET expiration_date = %s WHERE id = %s'):
                exp_date, row_id = params[0], params[1]
                for r in self.db.rows:
                    if r['id'] == row_id:
                        r['expiration_date'] = exp_date
                return
            if norm.startswith('UPDATE RegistrationCodes SET allow_song_sync = %s WHERE id = %s'):
                allowed_val, row_id = params[0], params[1]
                for r in self.db.rows:
                    if r['id'] == row_id:
                        r['allow_song_sync'] = allowed_val
                return
            if norm.startswith('UPDATE RegistrationCodes SET buyer_email_hash = %s'):
                email_hash, row_id = params[0], params[1]
                for r in self.db.rows:
                    if r['id'] == row_id and not r.get('buyer_email_hash'):
                        r['buyer_email_hash'] = email_hash
                return
            if norm.startswith('INSERT INTO RegistrationCodes'):
                if "'trial', 30" in norm:
                    code, exp_date, dev_id = params[0], params[1], params[2]
                    row_id = self.db.next_id
                    self.db.rows.append({
                        'id': row_id,
                        'registration_code': code,
                        'registration_type': 'trial',
                        'trial_days': 30,
                        'expiration_date': exp_date,
                        'is_used': 1,
                        'device_id': dev_id,
                        'hardware_device_id': None,
                        'allow_code_replacement': 0,
                        'allow_song_sync': 0,
                        'payment_order_id': None,
                        'buyer_email_hash': None,
                        'created_at': None,
                    })
                    self.lastrowid = row_id
                    self.db.next_id += 1
                    return
                code, order_id = params[0], params[1]
                buyer_email_hash = params[2] if len(params) > 2 else None
                if any(r['payment_order_id'] == order_id for r in self.db.rows):
                    raise RuntimeError(1062, "Duplicate entry for key 'uq_payment_order_id'")
                if any(r['registration_code'] == code for r in self.db.rows):
                    raise RuntimeError(1062, "Duplicate entry for key 'uq_registration_code'")
                self.db.rows.append({
                    'id': self.db.next_id,
                    'registration_code': code,
                    'registration_type': 'permanent',
                    'trial_days': None,
                    'expiration_date': None,
                    'is_used': 0,
                    'device_id': None,
                    'hardware_device_id': None,
                    'payment_order_id': order_id,
                    'buyer_email_hash': buyer_email_hash,
                    'created_at': None,
                })
                self.db.next_id += 1
                return
            self._one = None
            self._all = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return getattr(self, '_all', [])


class PurchaseConcurrencyTests(unittest.TestCase):
    def setUp(self):
        database = types.ModuleType('db')
        database.get_db_connection = lambda: None
        spec = importlib.util.spec_from_file_location(
            'purchase_concurrency_admin',
            Path(__file__).resolve().parents[1] / 'routes' / 'admin.py',
        )
        self.admin = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'db': database}):
            spec.loader.exec_module(self.admin)
        self.admin._schema_ready['pricing'] = False
        self.admin._schema_ready['payment_order'] = False
        self.admin._schema_ready['created_at'] = False
        self.admin._schema_ready['buyer_email_hash'] = False
        self.admin._schema_ready['allow_song_sync'] = False
        self.admin._schema_ready['trial_history'] = False
        self.admin._payment_rate_hits.clear()
        self.app = Flask(__name__)
        self.app.register_blueprint(self.admin.admin_bp)

    def test_concurrent_purchases_issue_unique_unused_permanent_codes_and_dedupe_same_order(self):
        db = ThreadSafePurchaseDb()

        def call_issue(idx):
            # 15 unique orders + 10 concurrent duplicate calls on REG-LOAD-000
            order_id = 'REG-LOAD-000' if idx >= 15 else f'REG-LOAD-{idx:03d}'
            hw = f'{idx % 15:064x}'
            with self.app.test_client() as client:
                res = client.post('/api/registration-codes/purchase-activate', json={
                    'order_id': order_id,
                    'device_id': f'dev-{idx % 15}',
                    'hardware_id': hw,
                })
                return res.status_code, res.get_json(), order_id

        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect), \
             patch.object(self.admin, '_verify_paid_registration_order', return_value=(True, None, 200)):
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(call_issue, range(25)))

        self.assertEqual(len(db.rows), 15)
        # DDL ensured once (2 payment_order + 1 created_at + 2 buyer_email_hash + 1 pricing = 6 total, NOT 25 * 6)
        self.assertEqual(db.ddl_calls, 6)
        for status, payload, _ in results:
            self.assertEqual(status, 200)
            self.assertTrue(payload['success'])
            self.assertEqual(payload['registration_type'], 'permanent')
            self.assertIsNone(payload['expiration_date'])
            self.assertFalse(payload['auto_activated'])
            self.assertRegex(payload['registration_code'], r'^[A-Z2-9]{5}-[A-Z2-9]{5}-[A-Z2-9]{5}-[A-Z2-9]{5}$')

        # All rows in DB remain unused (manual input required)
        for row in db.rows:
            self.assertEqual(row['is_used'], 0)
            self.assertIsNone(row['device_id'])
            self.assertIsNone(row['hardware_device_id'])

        # All 11 requests for REG-LOAD-000 received the exact same permanent code
        dup_codes = {payload['registration_code'] for _, payload, oid in results if oid == 'REG-LOAD-000'}
        self.assertEqual(len(dup_codes), 1)

    def _mock_gateway_response(self, payload):
        import json as _json

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return _json.dumps(payload).encode('utf-8')

        return _FakeResp()

    def test_purchase_activate_rejects_unpaid_forged_underpaid_and_wrong_type_orders(self):
        db = ThreadSafePurchaseDb()
        hw = 'a' * 64
        cases = [
            # Forged / not found order
            {'ok': False, 'error': 'Order not found.'},
            # Pending / unpaid order
            {'ok': True, 'paid': False, 'orderId': 'REG-FAKE-001', 'orderType': 'app_registration', 'amount': 1899.42},
            # Wrong order type (cheaper bible_translation order replayed for app registration)
            {'ok': True, 'paid': True, 'orderId': 'REG-FAKE-001', 'orderType': 'bible_translation', 'translation': 'NIV.json', 'amount': 199.42},
            # Client basePrice tampering attack (paid PHP 1.42 when live price is PHP 1899)
            {'ok': True, 'paid': True, 'orderId': 'REG-FAKE-001', 'orderType': 'app_registration', 'amount': 1.42, 'verifiedBy': 'notification_webhook'},
        ]
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect):
            for gw_payload in cases:
                with patch.object(self.admin.urllib.request, 'urlopen', return_value=self._mock_gateway_response(gw_payload)):
                    with self.app.test_client() as client:
                        res = client.post('/api/registration-codes/purchase-activate', json={
                            'order_id': 'REG-FAKE-001',
                            'device_id': 'dev-attacker',
                            'hardware_id': hw,
                        })
                        self.assertEqual(res.status_code, 402, f'Expected 402 for {gw_payload}')
                        self.assertFalse(res.get_json()['success'])
        self.assertEqual(len(db.rows), 0)

    def test_purchase_activate_accepts_verified_full_amount_and_manual_approval(self):
        db = ThreadSafePurchaseDb()
        hw = 'b' * 64
        good_payload = {
            'ok': True,
            'paid': True,
            'orderId': 'REG-REAL-001',
            'orderType': 'app_registration',
            'amount': 1899.55,
            'verifiedBy': 'notification_webhook',
        }
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect), \
             patch.object(self.admin.urllib.request, 'urlopen', return_value=self._mock_gateway_response(good_payload)):
            with self.app.test_client() as client:
                res = client.post('/api/registration-codes/purchase-activate', json={
                    'order_id': 'REG-REAL-001',
                    'device_id': 'dev-buyer',
                    'hardware_id': hw,
                })
                self.assertEqual(res.status_code, 200)
                self.assertTrue(res.get_json()['success'])
        self.assertEqual(len(db.rows), 1)

    def test_purchase_saves_hashed_email_and_supports_retrieve_and_admin_hash_search(self):
        db = ThreadSafePurchaseDb()
        hw = 'c' * 64
        good_payload = {
            'ok': True,
            'paid': True,
            'orderId': 'REG-EMAIL-001',
            'orderType': 'app_registration',
            'amount': 1899.00,
            'buyerEmail': 'Buyer@Church.org',
            'verifiedBy': 'notification_webhook',
        }
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect), \
             patch.object(self.admin.urllib.request, 'urlopen', return_value=self._mock_gateway_response(good_payload)):
            with self.app.test_client() as client:
                res = client.post('/api/registration-codes/purchase-activate', json={
                    'order_id': 'REG-EMAIL-001',
                    'device_id': 'dev-buyer-email',
                    'hardware_id': hw,
                    'buyer_email': 'Buyer@Church.org',
                })
                self.assertEqual(res.status_code, 200)
                issued_code = res.get_json()['registration_code']

                # Stored in DB as HMAC-SHA256 hash, never plaintext
                stored_hash = db.rows[0]['buyer_email_hash']
                self.assertRegex(stored_hash, r'^[0-9a-f]{64}$')
                self.assertNotIn('church.org', stored_hash)

                # Retrieve by email (case-insensitive & trimmed)
                ret = client.post('/api/registration-codes/retrieve-by-email', json={
                    'email': '  BUYER@church.org  ',
                })
                self.assertEqual(ret.status_code, 200)
                ret_json = ret.get_json()
                self.assertTrue(ret_json['success'])
                self.assertEqual(ret_json['registration_code'], issued_code)
                self.assertEqual(len(ret_json['codes']), 1)

                # Unknown email returns 404
                miss = client.post('/api/registration-codes/retrieve-by-email', json={
                    'email': 'other@church.org',
                })
                self.assertEqual(miss.status_code, 404)

                # Admin hash-email matches stored buyer_email_hash
                hashed_res = client.post('/api/registration-codes/hash-email', json={
                    'email': 'buyer@church.org',
                })
                self.assertEqual(hashed_res.status_code, 200)
                self.assertEqual(hashed_res.get_json()['email_hash'], stored_hash)

                # GET /api/registration-codes?email=... returns matching rows only
                search_res = client.get('/api/registration-codes?email=buyer@church.org')
                self.assertEqual(search_res.status_code, 200)
                self.assertEqual(len(search_res.get_json()['codes']), 1)
                self.assertEqual(search_res.get_json()['codes'][0]['registration_code'], issued_code)

    def test_super_admin_can_manually_expire_used_permanent_code(self):
        db = ThreadSafePurchaseDb()
        hw = 'e' * 64
        db.rows.append({
            'id': 42,
            'registration_code': 'PERM9-87654-ABCDE-12345',
            'registration_type': 'permanent',
            'trial_days': None,
            'expiration_date': None,
            'is_used': 1,
            'device_id': self.admin.hash_device_id('dev-perm'),
            'hardware_device_id': self.admin.hash_hardware_id(hw),
            'allow_code_replacement': 0,
            'payment_order_id': 'REG-PERM-042',
            'buyer_email_hash': None,
            'created_at': None,
        })
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect):
            with self.app.test_client() as client:
                exp = client.post('/api/registration-codes/42/expire')
                self.assertEqual(exp.status_code, 200)
                self.assertTrue(exp.get_json()['success'])
                self.assertIsNotNone(db.rows[0]['expiration_date'])

                # Check now reports is_expired=True for the expired permanent code
                chk = client.post('/api/registration-codes/check', json={
                    'device_id': 'dev-perm',
                    'hardware_id': hw,
                })
                self.assertEqual(chk.status_code, 200)
                self.assertTrue(chk.get_json()['is_expired'])

                # Re-redeeming the expired permanent code is rejected
                red = client.post('/api/registration-codes/redeem', json={
                    'registration_code': 'PERM9-87654-ABCDE-12345',
                    'device_id': 'dev-perm',
                    'hardware_id': hw,
                })
                self.assertEqual(red.status_code, 403)

    def test_song_sync_permission_defaults_false_and_can_be_toggled_per_registration(self):
        db = ThreadSafePurchaseDb()
        hw = 'f' * 64
        db.rows.append({
            'id': 77,
            'registration_code': 'SYNC1-23456-ABCDE-78901',
            'registration_type': 'permanent',
            'trial_days': None,
            'expiration_date': None,
            'is_used': 1,
            'device_id': self.admin.hash_device_id('dev-sync'),
            'hardware_device_id': self.admin.hash_hardware_id(hw),
            'allow_code_replacement': 0,
            'allow_song_sync': 0,
            'payment_order_id': 'REG-SYNC-077',
            'buyer_email_hash': None,
            'created_at': None,
        })
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect):
            with self.app.test_client() as client:
                # Default is not allowed
                chk0 = client.post('/api/registration-codes/check', json={
                    'device_id': 'dev-sync',
                    'hardware_id': hw,
                })
                self.assertEqual(chk0.status_code, 200)
                self.assertFalse(chk0.get_json()['allow_song_sync'])

                # Admin enables Sync Songs for this specific registration
                en = client.post('/api/registration-codes/77/song-sync', json={'allowed': True})
                self.assertEqual(en.status_code, 200)
                self.assertTrue(en.get_json()['allow_song_sync'])

                chk1 = client.post('/api/registration-codes/check', json={
                    'device_id': 'dev-sync',
                    'hardware_id': hw,
                })
                self.assertEqual(chk1.status_code, 200)
                self.assertTrue(chk1.get_json()['allow_song_sync'])

                # Admin disallows Sync Songs again
                dis = client.post('/api/registration-codes/77/song-sync', json={'allowed': False})
                self.assertEqual(dis.status_code, 200)
                self.assertFalse(dis.get_json()['allow_song_sync'])

                chk2 = client.post('/api/registration-codes/check', json={
                    'device_id': 'dev-sync',
                    'hardware_id': hw,
                })
                self.assertEqual(chk2.status_code, 200)
                self.assertFalse(chk2.get_json()['allow_song_sync'])

    def test_trial_is_once_per_machine_unless_admin_override_is_enabled(self):
        db = ThreadSafePurchaseDb()
        hw = '1' * 64
        with patch.object(self.admin, 'get_db_connection', side_effect=db.connect):
            with self.app.test_client() as client:
                # 1. First 30-day trial succeeds
                t1 = client.post('/api/registration-codes/start-trial', json={
                    'device_id': 'dev-trial-once',
                    'hardware_id': hw,
                })
                self.assertEqual(t1.status_code, 200)
                code1 = t1.get_json()['registration_code']
                row1_id = db.rows[0]['id']

                # 2. Admin expires the trial -> second trial attempt on same machine is blocked (409)
                exp1 = client.post(f'/api/registration-codes/{row1_id}/expire')
                self.assertEqual(exp1.status_code, 200)

                t2_blocked = client.post('/api/registration-codes/start-trial', json={
                    'device_id': 'dev-trial-once',
                    'hardware_id': hw,
                })
                self.assertEqual(t2_blocked.status_code, 409)

                # 3. Admin grants one-time re-trial override for that machine
                ov = client.post(f'/api/registration-codes/{row1_id}/allow-trial', json={'allowed': True})
                self.assertEqual(ov.status_code, 200)
                self.assertTrue(ov.get_json()['allow_re_trial'])

                chk = client.post('/api/registration-codes/check', json={
                    'device_id': 'dev-trial-once',
                    'hardware_id': hw,
                })
                self.assertTrue(chk.get_json()['allow_re_trial'])

                # 4. Same machine can now avail another 30-day trial, consuming the override
                t2_ok = client.post('/api/registration-codes/start-trial', json={
                    'device_id': 'dev-trial-once',
                    'hardware_id': hw,
                })
                self.assertEqual(t2_ok.status_code, 200)
                code2 = t2_ok.get_json()['registration_code']
                self.assertNotEqual(code1, code2)

                # 5. Even if the new trial row is deleted, DeviceTrialHistory still blocks a 3rd trial without override
                db.rows.clear()
                t3_blocked = client.post('/api/registration-codes/start-trial', json={
                    'device_id': 'dev-trial-once',
                    'hardware_id': hw,
                })
                self.assertEqual(t3_blocked.status_code, 409)


if __name__ == '__main__':
    unittest.main()
