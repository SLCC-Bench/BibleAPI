import unittest
from unittest.mock import patch
from flask import Flask
from local_security import install_local_security
from routes import admin as admin_routes


class _FakeCursor:
    def __init__(self, state):
        self._state = state
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        s = ' '.join(sql.split()).upper()
        if s.startswith('CREATE TABLE') or s.startswith('ALTER TABLE'):
            self._result = None
            return
        if 'FROM MAILSETTINGS' in s:
            self._result = [
                {'setting_key': k, 'setting_value': v}
                for k, v in self._state['mail_settings'].items()
            ]
            return
        if 'INTO MAILSETTINGS' in s:
            if 'SENDER_EMAIL' in s:
                self._state['mail_settings']['sender_email'] = params[0]
            elif 'GMAIL_APP_PASSWORD' in s:
                self._state['mail_settings']['gmail_app_password'] = params[0]
            self._result = None
            return
        if 'FROM REGISTRATIONCODES WHERE PAYMENT_ORDER_ID' in s:
            self._result = self._state['orders'].get(params[0])
            return
        self._result = None

    def fetchall(self):
        return self._result if isinstance(self._result, list) else []

    def fetchone(self):
        return self._result if isinstance(self._result, dict) else None


class _FakeConn:
    def __init__(self, state):
        self._state = state

    def cursor(self):
        return _FakeCursor(self._state)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class _FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.logged_in = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg):
        _FakeSMTP.sent.append({
            'host': self.host,
            'port': self.port,
            'login': self.logged_in,
            'from': msg['From'],
            'to': msg['To'],
            'subject': msg['Subject'],
            'body': msg.get_body(preferencelist=('plain',)).get_content(),
        })


class GmailSmtpFailoverTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.register_blueprint(admin_routes.admin_bp)
        self.client = self.app.test_client()
        self.state = {
            'mail_settings': {},
            'orders': {
                'REG-20261209-TEST01': {
                    'id': 101,
                    'registration_code': 'ABCDE-FGHIJ-KLMNO-PQRST',
                    'registration_type': 'permanent',
                },
            },
        }
        _FakeSMTP.sent.clear()
        admin_routes._recent_email_sends.clear()
        admin_routes._schema_ready['mail'] = False
        admin_routes._schema_ready['payment_order'] = True

    def test_mail_settings_and_smtp_backup_email(self):
        with patch.object(admin_routes, 'get_db_connection', side_effect=lambda: _FakeConn(self.state)), \
             patch.object(admin_routes.smtplib, 'SMTP_SSL', _FakeSMTP), \
             patch.dict('os.environ', {}, clear=False):
            # Initially unconfigured
            r0 = self.client.get('/api/mail-settings')
            self.assertEqual(r0.status_code, 200)
            self.assertEqual(r0.get_json()['smtp_configured'], False)

            # Save Gmail App Password with Google spaces -> stored clean, never echoed back
            r1 = self.client.put('/api/mail-settings', json={
                'sender_email': 'praisehub2026@gmail.com',
                'app_password': 'abcd efgh ijkl mnop',
            })
            self.assertEqual(r1.status_code, 200)
            body1 = r1.get_json()
            self.assertTrue(body1['success'])
            self.assertTrue(body1['smtp_configured'])
            self.assertNotIn('app_password', body1)
            self.assertEqual(self.state['mail_settings']['gmail_app_password'], 'abcdefghijklmnop')

            # Reject unknown/unverified order (anti-spam)
            r_bad = self.client.post('/api/registration-codes/send-backup-email', json={
                'order_id': 'REG-FAKE-0001',
                'registration_code': 'ABCDE-FGHIJ-KLMNO-PQRST',
                'buyer_email': 'buyer@example.com',
            })
            self.assertEqual(r_bad.status_code, 404)
            self.assertEqual(len(_FakeSMTP.sent), 0)

            # Valid paid order -> sends Gmail SMTP backup email from praisehub2026@gmail.com
            r_ok = self.client.post('/api/registration-codes/send-backup-email', json={
                'order_id': 'REG-20261209-TEST01',
                'registration_code': 'ABCDE-FGHIJ-KLMNO-PQRST',
                'buyer_email': 'buyer@example.com',
            })
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.get_json()['provider'], 'gmail_smtp')
            self.assertEqual(len(_FakeSMTP.sent), 1)
            self.assertEqual(_FakeSMTP.sent[0]['login'], ('praisehub2026@gmail.com', 'abcdefghijklmnop'))
            self.assertEqual(_FakeSMTP.sent[0]['to'], 'buyer@example.com')
            self.assertIn('ABCDE-FGHIJ-KLMNO-PQRST', _FakeSMTP.sent[0]['body'])

            # Duplicate call is deduped cleanly
            r_dup = self.client.post('/api/registration-codes/send-backup-email', json={
                'order_id': 'REG-20261209-TEST01',
                'registration_code': 'ABCDE-FGHIJ-KLMNO-PQRST',
                'buyer_email': 'buyer@example.com',
            })
            self.assertEqual(r_dup.status_code, 200)
            self.assertTrue(r_dup.get_json()['already_sent'])
            self.assertEqual(len(_FakeSMTP.sent), 1)

    def test_local_security_allows_runtime_token_for_backup_email_only(self):
        sec_app = Flask(__name__)
        sec_app.register_blueprint(admin_routes.admin_bp)
        with patch.dict('os.environ', {'BIBLEAPI_APP_TOKEN': 'test-runtime-token'}, clear=False):
            install_local_security(sec_app)
            sec_client = sec_app.test_client()
            # Without token -> 401
            r_unauth = sec_client.post('/api/registration-codes/send-backup-email', json={})
            self.assertEqual(r_unauth.status_code, 401)
            # With runtime token -> passes auth (reaches route validation 400, not 401)
            r_token = sec_client.post(
                '/api/registration-codes/send-backup-email',
                headers={'X-Praisehub-Token': 'test-runtime-token'},
                json={},
            )
            self.assertEqual(r_token.status_code, 400)
            # /api/mail-settings remains strictly admin-only even with runtime token
            r_mail = sec_client.get('/api/mail-settings', headers={'X-Praisehub-Token': 'test-runtime-token'})
            self.assertEqual(r_mail.status_code, 401)


if __name__ == '__main__':
    unittest.main()
