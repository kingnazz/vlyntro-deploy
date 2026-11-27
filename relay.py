"""Ciphertext relay between agents for promotions and migrations.

Servers never connect to each other. The source agent uploads an encrypted
archive in chunks; only the destination named when the transfer was planned
can download it. The controller stores ciphertext only: the data key is
wrapped to the destination agent (and an offline recovery key, if set).
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from control import ControlError
from protocol import ProtocolError

CHUNK = 6 * 1024 * 1024
LIFETIME = 7 * 86400
DEFAULT_LIMIT = 4 * 1024 ** 3
TOTAL_LIMIT = 16 * 1024 ** 3
KEY = re.compile(r'[a-f0-9]{32}')


class Relay:
    def __init__(self, store, root):
        self.store = store
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)

    def create(self, db, writer, readers, limit=DEFAULT_LIMIT):
        used = db.execute('SELECT coalesce(sum(limit_bytes), 0) FROM blobs WHERE expires > ?', (int(time.time()),)).fetchone()[0]
        if used + limit > TOTAL_LIMIT:
            raise ControlError('Relay storage is full. Finish or cancel other transfers first.')
        key = secrets.token_hex(16)
        db.execute("INSERT INTO blobs (key, server, bytes, sha256, created, expires, readers, chunks, complete, limit_bytes) "
                   "VALUES (?,?,0,'',?,?,?,0,0,?)", (key, writer, int(time.time()), int(time.time()) + LIFETIME,
                                                     json.dumps(readers), limit))
        return key

    def path(self, key, index=None):
        if not KEY.fullmatch(str(key)):
            raise ProtocolError('Invalid transfer key')
        directory = self.root / key
        return directory if index is None else directory / f'{index:06d}'

    def put(self, agent, body):
        key, index = body.get('key'), body.get('index')
        if type(index) is not int or not 0 <= index < 100000:
            raise ProtocolError('Invalid chunk')
        data = base64.b64decode(str(body.get('data', '')), validate=True)
        if len(data) > CHUNK:
            raise ProtocolError('Chunk too large')
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT * FROM blobs WHERE key=?', (key,)).fetchone()
            if row is None or row['server'] != agent or row['complete'] or row['expires'] < time.time():
                raise ProtocolError('Transfer is not open for this server')
            if index != row['chunks'] or row['bytes'] + len(data) > row['limit_bytes']:
                raise ControlError('Chunk out of order or transfer exceeds its limit')
            directory = self.path(key)
            directory.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(self.path(key, index), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            complete, digest, mismatch = 0, '', False
            if body.get('final') is True:
                hasher = hashlib.sha256()
                for number in range(index + 1):
                    hasher.update(self.path(key, number).read_bytes())
                digest = hasher.hexdigest()
                if digest != body.get('sha256'):
                    shutil.rmtree(directory, ignore_errors=True)
                    db.execute('UPDATE blobs SET chunks=0, bytes=0 WHERE key=?', (key,))
                    mismatch = True
                else:
                    complete = 1
            if not mismatch:
                db.execute('UPDATE blobs SET chunks=?, bytes=bytes+?, complete=?, sha256=? WHERE key=?',
                           (index + 1, len(data), complete, digest, key))
        if mismatch:
            # Raised after the transaction commits, so the reset sticks and the upload can start again.
            raise ControlError('Transfer checksum mismatch; upload again')
        return {'stored': index}

    def get(self, agent, body):
        key, index = body.get('key'), body.get('index')
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM blobs WHERE key=?', (key,)).fetchone()
        if row is None or agent not in json.loads(row['readers']) or not row['complete'] or row['expires'] < time.time():
            raise ProtocolError('Transfer is not available to this server')
        if type(index) is not int or not 0 <= index < row['chunks']:
            raise ProtocolError('Invalid chunk')
        return {'data': base64.b64encode(self.path(key, index).read_bytes()).decode(), 'final': index == row['chunks'] - 1,
                'sha256': row['sha256']}

    def sweep(self, executor=None):
        with self.store.connection(write=True) as db:
            for row in db.execute('SELECT key FROM blobs WHERE expires < ?', (int(time.time()),)).fetchall():
                shutil.rmtree(self.path(row['key']), ignore_errors=True)
                db.execute('DELETE FROM blobs WHERE key=?', (row['key'],))

    def discard(self, db, key):
        shutil.rmtree(self.path(key), ignore_errors=True)
        db.execute('DELETE FROM blobs WHERE key=?', (key,))


def upload(agent, key, path):
    """Agent side: send a file in sequential chunks with a whole-file checksum."""
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        index, current = 0, stream.read(CHUNK)
        while True:
            following = stream.read(CHUNK)
            digest.update(current)
            final = not following
            agent.send('blob-put', {'key': key, 'index': index, 'data': base64.b64encode(current).decode(), 'final': final,
                                    **({'sha256': digest.hexdigest()} if final else {})})
            if final:
                return digest.hexdigest()
            index, current = index + 1, following


def download(agent, key, path, expected):
    digest = hashlib.sha256()
    with open(path, 'xb') as stream:
        index = 0
        while True:
            reply = agent.send('blob-get', {'key': key, 'index': index})
            data = base64.b64decode(reply['data'], validate=True)
            stream.write(data)
            digest.update(data)
            if reply['final']:
                break
            index += 1
    if digest.hexdigest() != expected:
        raise ControlError('Downloaded transfer does not match its checksum')
    return digest.hexdigest()
