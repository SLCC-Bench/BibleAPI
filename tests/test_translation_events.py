import unittest
from unittest.mock import MagicMock, patch
from flask import Flask
from routes import translation_events as events


class TranslationEventsTests(unittest.TestCase):
    def test_signature_changes_when_import_revision_changes(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [{'id': 1, 'name': 'Example'}]
        cur.fetchone.side_effect = [{'revision': 10}, {'revision': 20}]
        with patch.object(events, 'get_db_connection', return_value=conn):
            self.assertNotEqual(events.translation_signature(), events.translation_signature())
        self.assertEqual(conn.close.call_count, 2)

    def test_stream_announces_initial_state_and_closes_cleanly(self):
        app = Flask(__name__)
        app.register_blueprint(events.translation_events_bp)
        with app.test_request_context('/api/translations/events'):
            with patch.object(events, 'translation_signature', return_value='one'):
                response = events.translation_events()
                stream = iter(response.response)
                self.assertIn('retry:', next(stream))
                self.assertIn('event: translations-changed', next(stream))
                response.close()

    def test_commit_notification_advances_revision(self):
        revision = events._revision
        events.notify_translation_change()
        self.assertEqual(events._revision, revision + 1)
