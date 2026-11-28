"""Read host snapshots and persist observed releases."""
import datetime as dt
import json
import os
import sqlite3
import stat
import threading
from contextlib import closing
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024
STALE_AFTER = dt.timedelta(minutes=3)
UTC = dt.timezone.utc


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Timestamp must be a string')
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timestamp requires a timezone')
    return parsed.astimezone(UTC)


def read_snapshot(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError('Snapshot must be a regular file')
        payload = stream.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise ValueError('Snapshot exceeds size limit')
    data = json.loads(payload)
    return data, validate_snapshot(data)


SECTIONS = ('domains', 'disks', 'listeners', 'services', 'repositories', 'containers', 'volumes', 'probes',
            'deployments', 'projects')


def validate_snapshot(data):
    """Check the shape of a host snapshot and return its collection time."""
    if not isinstance(data, dict) or data.get('schema') != 1:
        raise ValueError('Unsupported inventory schema')
    collected = timestamp(data.get('collected_at'))
    if collected > dt.datetime.now(UTC) + dt.timedelta(minutes=1):
        raise ValueError('Snapshot timestamp is in the future')
    if not isinstance(data.get('host'), str) or not data['host']:
        raise ValueError('Missing host')
    for key in SECTIONS:
        if key in data and (not isinstance(data[key], list) or any(not isinstance(row, dict) for row in data[key])):
            raise ValueError('Invalid inventory section')
    for key in ('resources', 'network', 'system'):
        if not isinstance(data.get(key, {}), dict):
            raise ValueError('Invalid inventory section')
    if not isinstance(data.get('errors'), list) or not all(isinstance(item, str) for item in data['errors']):
        raise ValueError('Invalid inventory section')
    for row in data.get('containers', []):
        if not isinstance(row.get('name'), str) or not isinstance(row.get('project', ''), str):
            raise ValueError('Invalid container record')
    return collected


def observe(connection, data, collected):
    """Record first sightings and subsequent container replacements once per source sample."""
    host = data['host']
    at = collected.isoformat()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute('CREATE TABLE IF NOT EXISTS inventory_cursor (host TEXT PRIMARY KEY, collected TEXT NOT NULL)')
        connection.execute('''CREATE TABLE IF NOT EXISTS releases (
            host TEXT NOT NULL, name TEXT NOT NULL, created TEXT NOT NULL, recorded TEXT NOT NULL,
            image TEXT NOT NULL, version TEXT NOT NULL, activity TEXT NOT NULL,
            PRIMARY KEY (host, name, created)
        )''')
        connection.execute('CREATE INDEX IF NOT EXISTS releases_by_host ON releases (host, recorded DESC)')
        previous = connection.execute('SELECT collected FROM inventory_cursor WHERE host=?', (host,)).fetchone()
        if previous and previous[0] >= at:
            return
        for row in data.get('containers', []):
            if row.get('state') not in ('running', 'restarting', 'paused'):
                continue
            name, created, image = row.get('name'), row.get('created'), row.get('image')
            if not all(isinstance(value, str) and value for value in (name, created, image)):
                continue
            try:
                created = timestamp(created).isoformat()
            except ValueError:
                continue
            version = row.get('revision') or row.get('image_id') or image
            existed = connection.execute('SELECT 1 FROM releases WHERE host=? AND name=? LIMIT 1',
                                         (host, name)).fetchone()
            connection.execute('INSERT OR IGNORE INTO releases VALUES (?,?,?,?,?,?,?)',
                               (host, name, created, at, image, version, 'Replacement observed' if existed else 'First seen'))
        connection.execute('''INSERT INTO inventory_cursor VALUES (?,?)
            ON CONFLICT(host) DO UPDATE SET collected=excluded.collected''', (host, at))
        # Cap storage per host, retaining the last sightings for active workloads.
        connection.execute('''DELETE FROM releases WHERE host=? AND rowid IN (
            SELECT rowid FROM releases WHERE host=? AND created < (
                SELECT MAX(created) FROM releases newer WHERE newer.host=releases.host AND newer.name=releases.name
            ) ORDER BY recorded DESC, rowid DESC LIMIT -1 OFFSET 1000
        )''', (host, host))


def history(connection, host):
    return connection.execute('''SELECT name,created,recorded,image,version,activity FROM releases
        WHERE host=? ORDER BY recorded DESC, created DESC, name LIMIT 50''', (host,)).fetchall()


class Monitor:
    def __init__(self, path, db_path):
        self.path = Path(path)
        self.db_path = db_path
        self.lock = threading.Lock()
        self.snapshot = None
        self.collected = None
        self.failure = False
        self.releases = []

    def refresh(self):
        try:
            data, collected = read_snapshot(self.path)
            with self.lock:
                if self.collected and (collected < self.collected or data['host'] != self.snapshot['host']):
                    raise ValueError('Unexpected snapshot source or timestamp')
            with closing(sqlite3.connect(self.db_path, timeout=5)) as connection:
                observe(connection, data, collected)
                releases = history(connection, data['host'])
        except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
            with self.lock:
                self.failure = True
            return
        with self.lock:
            self.snapshot = data
            self.collected = collected
            self.releases = releases
            self.failure = False

    def view(self):
        with self.lock:
            if self.snapshot is None:
                return None, [], 'unavailable'
            if self.failure or dt.datetime.now(UTC) - self.collected > STALE_AFTER:
                return self.snapshot, self.releases, 'stale'
            status = 'partial' if self.snapshot['errors'] else 'live'
            return self.snapshot, self.releases, status

    def run(self, stop, interval=15):
        while not stop.wait(interval):
            self.refresh()
