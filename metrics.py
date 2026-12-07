"""Time-series storage with rollups, range queries, percentiles and capacity forecasts.

Raw one-minute samples are kept for 48 hours, 15-minute rollups for 35 days
and 6-hour rollups for 400 days. Series are keyed by server, scope (``host``,
``c:<container>``, ``p:<project>``, ``v:<volume>``) and metric name.
"""
import contextlib
import math
import sqlite3
import threading
import time

RAW_RETENTION = 48 * 3600
TIERS = {900: 35 * 86400, 21600: 400 * 86400}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY, server TEXT NOT NULL, scope TEXT NOT NULL, metric TEXT NOT NULL,
    UNIQUE (server, scope, metric)
);
CREATE TABLE IF NOT EXISTS samples (
    series INTEGER NOT NULL, at INTEGER NOT NULL, value REAL NOT NULL, PRIMARY KEY (series, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS rollups (
    series INTEGER NOT NULL, tier INTEGER NOT NULL, bucket INTEGER NOT NULL,
    avg REAL NOT NULL, max REAL NOT NULL, min REAL NOT NULL, n INTEGER NOT NULL,
    PRIMARY KEY (series, tier, bucket)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS rollup_cursor (tier INTEGER PRIMARY KEY, upto INTEGER NOT NULL);
'''


class Metrics:
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()
        self.cache = {}
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            yield db

    def _series(self, db, server, scope, metric, create=True):
        key = (server, scope, metric)
        if key in self.cache:
            return self.cache[key]
        row = db.execute('SELECT id FROM series WHERE server=? AND scope=? AND metric=?', key).fetchone()
        if row is None:
            if not create:
                return None
            row = (db.execute('INSERT INTO series (server, scope, metric) VALUES (?,?,?)', key).lastrowid,)
        self.cache[key] = row[0]
        return row[0]

    def record(self, server, at, points):
        """Store (scope, metric, value) points. Non-finite values are dropped."""
        at = int(at) // 60 * 60
        with self.lock, self.connection() as db:
            for scope, metric, value in points:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    continue
                series = self._series(db, server, scope, metric)
                db.execute('INSERT OR REPLACE INTO samples VALUES (?,?,?)', (series, at, float(value)))

    def rollup(self, now=None):
        now = int(now if now is not None else time.time())
        with self.lock, self.connection() as db:
            for tier in TIERS:
                row = db.execute('SELECT upto FROM rollup_cursor WHERE tier=?', (tier,)).fetchone()
                if row is None:
                    # First run: include any backfilled history before raw samples are pruned.
                    oldest = db.execute('SELECT min(at) FROM samples').fetchone()[0]
                    row = ((oldest if oldest is not None else now) // tier * tier,)
                start = row[0]
                end = now // tier * tier
                if end <= start:
                    continue
                db.execute('''INSERT OR REPLACE INTO rollups
                    SELECT series, ?, at / ? * ?, avg(value), max(value), min(value), count(*)
                    FROM samples WHERE at >= ? AND at < ? GROUP BY series, at / ?''',
                           (tier, tier, tier, start, end, tier))
                db.execute('INSERT OR REPLACE INTO rollup_cursor VALUES (?,?)', (tier, end))
            db.execute('DELETE FROM samples WHERE at < ?', (now - RAW_RETENTION,))
            for tier, keep in TIERS.items():
                db.execute('DELETE FROM rollups WHERE tier=? AND bucket < ?', (tier, now - keep))

    def drop_server(self, server):
        with self.lock, self.connection() as db:
            ids = [row[0] for row in db.execute('SELECT id FROM series WHERE server=?', (server,))]
            for series in ids:
                db.execute('DELETE FROM samples WHERE series=?', (series,))
                db.execute('DELETE FROM rollups WHERE series=?', (series,))
            db.execute('DELETE FROM series WHERE server=?', (server,))
            self.cache = {key: value for key, value in self.cache.items() if key[0] != server}

    def query(self, server, scope, metric, seconds, points=96, now=None):
        """Return [(bucket_start, avg, max)] covering the last ``seconds``."""
        now = int(now if now is not None else time.time())
        start = now - seconds
        step = max(60, seconds // max(1, points) // 60 * 60)
        with self.connection() as db:
            series = self._series(db, server, scope, metric, create=False)
            if series is None:
                return []
            if seconds <= RAW_RETENTION:
                rows = db.execute('''SELECT at / ? * ?, avg(value), max(value) FROM samples
                    WHERE series=? AND at >= ? GROUP BY at / ? ORDER BY 1''', (step, step, series, start, step))
            else:
                tier = 900 if seconds <= TIERS[900] else 21600
                step = max(step, tier)
                rows = db.execute('''SELECT bucket / ? * ?, sum(avg * n) / sum(n), max(max) FROM rollups
                    WHERE series=? AND tier=? AND bucket >= ? GROUP BY bucket / ? ORDER BY 1''',
                                  (step, step, series, tier, start, step))
            return [(int(at), avg, peak) for at, avg, peak in rows]

    def coverage(self, server, scope, metric, days=30, now=None):
        """Share of 15-minute slots with at least one sample, per UTC day: [(day_start, fraction or None)].

        A day before the series' first sample is None (no data), so a new server is not shown as down.
        The current day counts only the slots that have started.
        """
        now = int(now if now is not None else time.time())
        slot = 900
        first_day = now // 86400 * 86400 - (days - 1) * 86400
        with self.connection() as db:
            series = self._series(db, server, scope, metric, create=False)
            if series is None:
                return [(first_day + day * 86400, None) for day in range(days)]
            slots = {row[0] for row in db.execute(
                'SELECT DISTINCT bucket FROM rollups WHERE series=? AND tier=? AND bucket >= ?', (series, slot, first_day))}
            slots |= {row[0] for row in db.execute(
                'SELECT DISTINCT at / ? * ? FROM samples WHERE series=? AND at >= ?', (slot, slot, series, first_day))}
            earliest = db.execute('SELECT min(at) FROM samples WHERE series=?', (series,)).fetchone()[0]
            rolled = db.execute('SELECT min(bucket) FROM rollups WHERE series=?', (series,)).fetchone()[0]
        known = [value for value in (earliest, rolled) if value is not None]
        if not known:
            return [(first_day + day * 86400, None) for day in range(days)]
        since = min(known) // slot * slot
        out = []
        for day in range(days):
            start = first_day + day * 86400
            begin, end = max(start, since), min(start + 86400, now // slot * slot + slot)
            expected = (end - begin) // slot
            if expected <= 0:
                out.append((start, None))
                continue
            seen = sum(1 for value in slots if begin <= value < end)
            out.append((start, min(1.0, seen / expected)))
        return out

    def latest(self, server, scope, metric):
        with self.connection() as db:
            series = self._series(db, server, scope, metric, create=False)
            if series is None:
                return None
            row = db.execute('SELECT value FROM samples WHERE series=? ORDER BY at DESC LIMIT 1', (series,)).fetchone()
            return row[0] if row else None

    def distribution(self, server, scope, metric, seconds, now=None):
        """Peak-preserving percentiles: raw samples when available, else rollup maxima."""
        now = int(now if now is not None else time.time())
        with self.connection() as db:
            series = self._series(db, server, scope, metric, create=False)
            if series is None:
                return None
            values = [row[0] for row in db.execute(
                'SELECT value FROM samples WHERE series=? AND at >= ?', (series, now - seconds))]
            first = db.execute('SELECT min(at) FROM samples WHERE series=?', (series,)).fetchone()[0]
            span = now - first if first else 0
            if seconds > RAW_RETENTION:
                rolled = [row for row in db.execute(
                    'SELECT bucket, max FROM rollups WHERE series=? AND tier=900 AND bucket >= ?',
                    (series, now - seconds))]
                if rolled:
                    values = values + [peak for _, peak in rolled]
                    span = max(span, now - min(bucket for bucket, _ in rolled))
        if not values:
            return None
        values.sort()

        def pick(fraction):
            return values[min(len(values) - 1, math.ceil(fraction * len(values)) - 1)]
        return {'p50': pick(.50), 'p95': pick(.95), 'p99': pick(.99), 'max': values[-1],
                'samples': len(values), 'span_seconds': span}

    def forecast(self, server, scope, metric, capacity, days=30, now=None):
        """Least-squares trend of daily peaks. Returns days until ``capacity`` or None."""
        rows = self.query(server, scope, metric, days * 86400, points=days, now=now)
        peaks = [(at / 86400, peak) for at, _, peak in rows]
        if len(peaks) < 3 or not capacity:
            return {'days': None, 'slope_per_day': None, 'points': len(peaks)}
        mean_x = sum(x for x, _ in peaks) / len(peaks)
        mean_y = sum(y for _, y in peaks) / len(peaks)
        spread = sum((x - mean_x) ** 2 for x, _ in peaks)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in peaks) / spread if spread else 0
        current = peaks[-1][1]
        if slope <= 0 or current >= capacity:
            remaining = 0 if current >= capacity else None
        else:
            remaining = (capacity - current) / slope
        return {'days': remaining, 'slope_per_day': slope, 'points': len(peaks)}
