"""Local pricing change SSE notifications mirroring registration events."""
import unittest
from unittest.mock import patch

import test_registration_reuse as fixtures


class _PricingConn:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.values = {
            'app_registration_price_php': 1899.0,
            'bible_translation_price_php': 199.0,
        }

    def cursor(self):
        return _PricingCur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class _PricingCur:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, sql, params=None):
        norm = ' '.join(sql.split())
        if norm.startswith('INSERT INTO PricingSettings'):
            self.conn.values[params[0]] = float(params[1])
        elif norm.startswith('SELECT setting_key, amount_php FROM PricingSettings'):
            self._rows = [{'setting_key': k, 'amount_php': v} for k, v in self.conn.values.items()]

    def fetchall(self):
        return self._rows


class PricingEventTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.RegistrationReuseTests.setUpClass.__func__)

    def test_stream_reconciles_on_connect_and_notifies_after_change_without_db(self):
        with patch.object(self.admin, 'get_db_connection') as database:
            response = self.client.get('/api/pricing/events', buffered=False)
            try:
                self.assertEqual(response.mimetype, 'text/event-stream')
                self.assertIn(b'event: pricing-changed', next(response.response))
                self.admin._notify_pricing_changed()
                self.assertEqual(next(response.response), b'event: pricing-changed\ndata: {}\n\n')
                database.assert_not_called()
            finally:
                response.close()

    def test_idle_heartbeat_does_not_query_db_or_emit_a_change(self):
        with patch.object(self.admin, 'get_db_connection') as database:
            response = self.client.get('/api/pricing/events', buffered=False)
            try:
                next(response.response)
                with patch.object(self.admin._pricing_changes, 'wait_for', return_value=False):
                    self.assertEqual(next(response.response), b': keep-alive\n\n')
                database.assert_not_called()
            finally:
                response.close()

    def test_stream_is_not_exposed_to_remote_clients(self):
        response = self.client.get('/api/pricing/events', environ_overrides={'REMOTE_ADDR': '192.168.1.20'})
        self.assertEqual(response.status_code, 403)

    def test_pricing_update_publishes_only_after_commit(self):
        conn = _PricingConn()
        self.admin._schema_ready['pricing'] = True
        with patch.object(self.admin, 'get_db_connection', return_value=conn), \
                patch.object(self.admin, '_notify_pricing_changed',
                             side_effect=lambda *_args: self.assertEqual(conn.commits, 1)) as notify:
            response = self.client.put('/api/pricing', json={'app_registration_price_php': 999, 'bible_translation_price_php': 50})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['app_registration_price_php'], 999.0)
            self.assertEqual(response.json['bible_translation_price_php'], 50.0)
            notify.assert_called_once()
            pushed = notify.call_args[0][0]
            self.assertEqual(pushed['app_registration_price_php'], 999.0)
            self.assertEqual(pushed['bible_translation_price_php'], 50.0)

    def test_rejected_pricing_update_publishes_nothing(self):
        with patch.object(self.admin, '_notify_pricing_changed') as notify:
            response = self.client.put('/api/pricing', json={'app_registration_price_php': -5})
            self.assertEqual(response.status_code, 400)
            notify.assert_not_called()


if __name__ == '__main__':
    unittest.main()
