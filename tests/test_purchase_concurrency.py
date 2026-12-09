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
        self.ddl_calls = 0
        self.next_id = 1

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
            if norm.startswith('SELECT') and 'WHERE payment_order_id = %s' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('payment_order_id') == params[0]), None)
                return
            if norm.startswith('SELECT') and 'WHERE hardware_device_id =' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('hardware_device_id') == params[0]), None)
                return
            if norm.startswith('SELECT') and 'WHERE device_id =' in norm:
                self._one = next((dict(r) for r in self.db.rows if r.get('device_id') == params[0]), None)
                return
            if norm.startswith('INSERT INTO RegistrationCodes'):
                code, order_id = params[0], params[1]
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
                })
                self.db.next_id += 1
                return
            self._one = None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return []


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
        # DDL ensured once (2 ALTERs for payment_order + 1 ALTER for created_at + 1 CREATE for pricing = 4 total, NOT 25 * 4)
        self.assertEqual(db.ddl_calls, 4)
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


if __name__ == '__main__':
    unittest.main()
