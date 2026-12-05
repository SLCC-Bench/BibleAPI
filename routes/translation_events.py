"""Notify desktop clients after Bible translation commits."""
import hashlib
import json
from threading import Condition
from flask import Blueprint, Response
from db import get_db_connection

translation_events_bp = Blueprint('translation_events', __name__)
_changed = Condition()
_revision = 0


def notify_translation_change():
    global _revision
    with _changed:
        _revision += 1
        _changed.notify_all()


def translation_signature():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute('SELECT id, name, language, abbreviation, year FROM translations ORDER BY id')
            translations = cur.fetchall()
            # Imports replace verse records, so their auto-increment IDs advance.
            cur.execute('SELECT MAX(id) AS revision FROM verses')
            revision = cur.fetchone()
        return hashlib.sha256(json.dumps([translations, revision], sort_keys=True, default=str).encode()).hexdigest()
    finally:
        conn.close()


@translation_events_bp.route('/api/translations/events')
def translation_events():
    def stream():
        previous = None
        with _changed:
            revision = _revision
        yield 'retry: 10000\n\n'
        while True:
            try:
                signature = translation_signature()
                if signature != previous:
                    previous = signature
                    yield 'event: translations-changed\ndata: {}\n\n'
                else:
                    yield ': keep-alive\n\n'
            except Exception:
                yield ': translation service unavailable\n\n'
            with _changed:
                _changed.wait_for(lambda: revision != _revision, timeout=25)
                revision = _revision
    return Response(stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no',
    })
