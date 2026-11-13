"""Hosted BibleAPI blueprint; installed by the release relay setup instructions."""
import hashlib
import hmac
import json
import os
import re
from threading import Condition

from flask import Blueprint, Response, jsonify, request

release_events_bp = Blueprint('release_events', __name__)
_changed = Condition()
_revision = 0


@release_events_bp.route('/api/releases/notify', methods=['POST'])
def notify_release():
    global _revision
    secret = os.environ.get('RELEASE_RELAY_SECRET', '')
    if not secret:
        return jsonify(error='Release relay is not configured.'), 503
    if request.content_length is None or request.content_length > 4096:
        return jsonify(error='Invalid payload size.'), 413
    body = request.get_data()
    expected = 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get('X-Release-Signature', '')):
        return jsonify(error='Invalid signature.'), 403
    try:
        data = json.loads(body)
        valid = (isinstance(data, dict)
                 and data.get('repository') == 'SLCC-Bench/Praisehub'
                 and isinstance(data.get('tag'), str)
                 and re.fullmatch(r'v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?', data['tag']))
    except (ValueError, UnicodeDecodeError):
        valid = False
    if not valid:
        return jsonify(error='Invalid release payload.'), 400
    with _changed:
        _revision += 1
        _changed.notify_all()
    return jsonify(ok=True)


@release_events_bp.route('/api/releases/events', methods=['GET'])
def release_events():
    def stream():
        with _changed:
            revision = _revision
        # Catch releases missed while offline, including relay restarts.
        yield 'retry: 10000\nevent: release-changed\ndata: {}\n\n'
        while True:
            with _changed:
                changed = _changed.wait_for(lambda: revision != _revision, timeout=25)
                revision = _revision
            yield ('event: release-changed\ndata: {}\n\n'
                   if changed else ': keep-alive\n\n')
    return Response(stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no',
    })
