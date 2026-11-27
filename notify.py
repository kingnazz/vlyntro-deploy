"""Operator notifications: one signed webhook, throttled per event, recorded in the audit journal.

The payload is Slack-compatible (a ``text`` field) and carries structured fields, so the same URL can be a
Slack or Teams incoming webhook, an email relay, or Vlyntro CRM. The signature header is
``Vlyntro-Signature: t=<unix time>,v1=<hex HMAC-SHA256 of "t.body">``, the same scheme as CRM events.
Without a configured URL nothing is sent and the dashboard says so; events are still recorded.
"""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

THROTTLE = 6 * 3600
SEVERITIES = ('critical', 'warning', 'info')


def signature(secret, timestamp, body):
    digest = hmac.new(secret.encode(), f'{timestamp}.'.encode() + body, hashlib.sha256).hexdigest()
    return f't={timestamp},v1={digest}'


def deliver(url, secret, event, timeout=10):
    body = json.dumps(event, separators=(',', ':')).encode()
    stamp = int(time.time())
    request = urllib.request.Request(url, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'User-Agent': 'VlyntroDeploy',
        'Vlyntro-Signature': signature(secret, stamp, body)})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def notify(store, settings, key, severity, summary, detail='', throttle=THROTTLE, now=None):
    """Record and (when configured) send one notification. Returns 'sent', 'not configured', 'failed' or 'throttled'."""
    now = int(now if now is not None else time.time())
    severity = severity if severity in SEVERITIES else 'warning'
    with store.connection(write=True) as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', ('notify.last.' + key,)).fetchone()
        if row and now - json.loads(row[0]) < throttle:
            return 'throttled'
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('notify.last.' + key, json.dumps(now)))
    event = {'event': key.split(':', 1)[0], 'key': key, 'severity': severity, 'summary': summary, 'detail': detail,
             'at': now, 'text': f'[{severity}] {summary}' + (f'\n{detail}' if detail else '')}
    url, secret = settings.get('webhook_url', ''), settings.get('webhook_secret', '')
    outcome = 'not configured' if not url else ('sent' if deliver(url, secret, event) else 'failed')
    with store.connection(write=True) as db:
        store.record(db, {'id': key[:64], 'actor': 'system:notify', 'server': 'controller', 'project': 'notifications',
                          'action': 'notify'}, outcome, f'{severity}: {summary}'[:300])
    return outcome


def clear(store, key):
    """Forget the throttle for an event that recovered, so the next failure is reported at once."""
    with store.connection(write=True) as db:
        db.execute('DELETE FROM settings WHERE key=?', ('notify.last.' + key,))
