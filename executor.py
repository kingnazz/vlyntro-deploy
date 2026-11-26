"""Private Unix-socket executor with a persistent, single-worker operation queue."""
import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import socketserver
import sqlite3
import threading
import time
from pathlib import Path

from access import Access
from control import ACTIONS, REPLY_LIMIT, REQUEST_LIMIT, ControlError
from runtime import NAME, PROTECTED, OutcomeUnknown, actions_for, checked_policy, execute, service_logs

HOST = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, project TEXT NOT NULL, action TEXT NOT NULL,
    status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL, detail TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_job ON jobs(project)
    WHERE status IN ('queued', 'running', 'needs review');
CREATE TABLE IF NOT EXISTS journal (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at INTEGER NOT NULL, actor TEXT NOT NULL,
    project TEXT NOT NULL, action TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archives (project TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS servers (
    host TEXT PRIMARY KEY, label TEXT NOT NULL, environment TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS migrations (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL, actor TEXT NOT NULL, at INTEGER NOT NULL
);
'''


def now():
    return int(time.time())


class Store:
    def __init__(self, path):
        self.path = path
        with self.connection() as db:
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def connection(self, write=False):
        with contextlib.closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def record(db, row, event, detail=''):
        db.execute('INSERT INTO journal (id, at, actor, project, action, event, detail) VALUES (?,?,?,?,?,?,?)',
                   (row['id'], now(), row['actor'], row['project'], row['action'], event, detail))

    def overview(self):
        with self.connection() as db:
            return {
                'jobs': [dict(row) for row in db.execute('''SELECT * FROM jobs WHERE status != 'draft'
                                                           ORDER BY updated DESC, rowid DESC LIMIT 30''')],
                'audit': [dict(row) for row in db.execute('SELECT * FROM journal ORDER BY seq DESC LIMIT 30')],
                'archives': [row[0] for row in db.execute('SELECT project FROM archives')],
                'servers': [dict(row) for row in db.execute('SELECT * FROM servers ORDER BY label LIMIT 50')],
                'migrations': [dict(row) for row in db.execute('SELECT * FROM migrations ORDER BY rowid DESC LIMIT 20')],
            }

    def draft(self, actor, project, action):
        job = secrets.token_hex(16)
        with self.connection(write=True) as db:
            db.execute("DELETE FROM jobs WHERE status='draft' AND created<?", (now()-300,))
            if db.execute("SELECT count(*) FROM jobs WHERE actor=? AND status='draft'", (actor,)).fetchone()[0] >= 10:
                raise ControlError('Too many pending confirmations')
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)',
                       (job, actor, project, action, 'draft', now(), now(), ''))
        return {'id': job, 'action': action, 'project': project}

    def confirm(self, actor, job, confirmation, permitted):
        with self.connection(write=True) as db:
            row = db.execute('SELECT * FROM jobs WHERE id=? AND actor=?', (job, actor)).fetchone()
            if row is None or confirmation != f"{row['action'].upper()} {row['project']}":
                raise ControlError('The typed confirmation did not match')
            permitted(row['project'], row['action'])
            if row['status'] != 'draft':
                return job
            if row['created'] < now() - 300:
                raise ControlError('Confirmation expired')
            if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] >= 12:
                raise ControlError('Execution queue is full')
            try:
                db.execute("UPDATE jobs SET status='queued', updated=? WHERE id=?", (now(), job))
            except sqlite3.IntegrityError as error:
                raise ControlError('A job is active or awaiting review for this project') from error
            self.record(db, row, 'queued')
        return job

    def claim(self):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY updated, rowid LIMIT 1").fetchone()
            if row is not None:
                db.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (now(), row['id']))
                self.record(db, row, 'running')
                saved = db.execute('SELECT data FROM archives WHERE project=?', (row['project'],)).fetchone()
                return row, json.loads(saved[0]) if saved else None
            return None

    def finish(self, row, status, detail='', result=None):
        with self.connection(write=True) as db:
            if status == 'succeeded' and row['action'] == 'archive':
                db.execute('INSERT INTO archives VALUES (?,?)',
                           (row['project'], json.dumps({'project': row['project'], **result})))
            if status == 'succeeded' and row['action'] == 'restore':
                db.execute('DELETE FROM archives WHERE project=?', (row['project'],))
            db.execute('UPDATE jobs SET status=?, updated=?, detail=? WHERE id=?', (status, now(), detail, row['id']))
            self.record(db, row, status, detail)

    def recover_interrupted(self):
        with self.connection(write=True) as db:
            rows = db.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
            for row in rows:
                detail = 'Executor stopped during the action. Check the workload before acknowledging.'
                db.execute("UPDATE jobs SET status='needs review', updated=?, detail=? WHERE id=?",
                           (now(), detail, row['id']))
                self.record(db, row, 'needs review', detail)

    def acknowledge(self, job):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND status='needs review'", (job,)).fetchone()
            if row is None:
                raise ControlError('Job is not awaiting review')
            detail = 'Reconciled by the host operator'
            db.execute("UPDATE jobs SET status='interrupted', updated=?, detail=? WHERE id=?", (now(), detail, job))
            self.record(db, row, 'acknowledged', detail)

    def register(self, actor, host, label, environment):
        if not HOST.fullmatch(host) or not 1 <= len(label) <= 60 or environment not in ('development', 'isolated'):
            raise ControlError('Enter a server ID, name and non-production environment')
        with self.connection(write=True) as db:
            if db.execute('SELECT count(*) FROM servers').fetchone()[0] >= 50:
                raise ControlError('Server registry is full')
            try:
                db.execute('INSERT INTO servers VALUES (?,?,?,?)', (host, label, environment, now()))
            except sqlite3.IntegrityError as error:
                raise ControlError('Server ID already registered') from error
            self.record(db, dict(id=host, actor=actor, project=host, action='register'), 'pending enrollment')
        return host

    def migration(self, actor, source, destination):
        with self.connection(write=True) as db:
            target = db.execute('SELECT environment FROM servers WHERE host=?', (destination,)).fetchone()
            if not target or target[0] != 'isolated':
                raise ControlError('Register an isolated destination to prepare a rehearsal')
            if db.execute('SELECT count(*) FROM migrations').fetchone()[0] >= 100:
                raise ControlError('Migration plan registry is full')
            job = secrets.token_hex(16)
            db.execute('INSERT INTO migrations VALUES (?,?,?,?,?)', (job, source, destination, actor, now()))
            self.record(db, dict(id=job, actor=actor, project=source, action='migration plan'), 'draft saved')
        return job


class Executor:
    def __init__(self, store, access, policy_path, backup_dir, operations=False):
        self.store = store
        self.access = access
        self.policy_path = policy_path
        self.backup_dir = backup_dir
        self.operations = operations

    def permitted(self, project, action):
        if not self.operations or action not in actions_for(project, checked_policy(self.policy_path).get(project, {})):
            raise ControlError('This action is unavailable for the selected project')

    def handle(self, request):
        actor = self.access.identity(request.get('assertion'))
        if not actor:
            raise ControlError('Cloudflare Access identity required')
        route = request.get('route')
        rules = checked_policy(self.policy_path)
        if route == 'overview':
            data = self.store.overview()
            data['projects'] = {
                key: {'environment': 'protected' if key in PROTECTED else rule.get('environment', 'protected'),
                      'service': rule['service'], 'logs': bool(rule.get('logs')),
                      'actions': actions_for(key, rule) if self.operations else []}
                for key, rule in rules.items()
            }
            if actor not in self.access.operators:
                data['audit'] = []
                for job in data['jobs']:
                    job.pop('actor', None)
                for project in data['projects'].values():
                    project.update(actions=[], logs=False)
            return data
        if actor not in self.access.operators:
            raise ControlError('Operator role required')
        value = lambda key: request[key] if isinstance(request.get(key), str) else ''
        project, action = value('project'), value('action')
        if route == 'logs':
            return service_logs(project, rules.get(project, {}))
        if route == 'review':
            self.permitted(project, action)
            return self.store.draft(actor, project, action)
        if route == 'confirm':
            return self.store.confirm(actor, value('id'), value('confirmation'), self.permitted)
        if route == 'register':
            return self.store.register(actor, value('host').strip(), value('label').strip(), value('environment'))
        if route == 'migration':
            if not NAME.fullmatch(project) or project not in rules:
                raise ControlError('Review the source Compose project on the host before saving a migration plan')
            return self.store.migration(actor, project, value('destination'))
        raise ControlError('Unknown executor request')

    def run_job(self):
        claimed = self.store.claim()
        if not claimed:
            return False
        row, archive = claimed
        try:
            self.permitted(row['project'], row['action'])
            if row['actor'] not in self.access.operators or row['updated'] < now() - 600:
                raise ControlError('Operator authorization or queue approval expired')
            rule = checked_policy(self.policy_path)[row['project']]
            result = execute(row['project'], rule, row['action'], row['id'], self.backup_dir, archive)
        except OutcomeUnknown as error:
            self.store.finish(row, 'needs review', str(error))
        except ControlError as error:
            self.store.finish(row, 'failed', str(error))
        except (OSError, ValueError, TypeError, KeyError):
            self.store.finish(row, 'needs review', 'The executor could not verify the outcome. Check the workload.')
        else:
            detail = 'Backup ' + result['backup'] if 'backup' in result else result.get('image', '')
            self.store.finish(row, 'succeeded', detail, result)
        return True

    def work(self, stop):
        while not stop.is_set():
            if not self.run_job():
                stop.wait(1)


class RequestHandler(socketserver.StreamRequestHandler):
    timeout = 4

    def handle(self):
        try:
            line = self.rfile.readline(REQUEST_LIMIT + 1)
            if len(line) > REQUEST_LIMIT or not line.endswith(b'\n'):
                return
            data = json.loads(line)
            if not isinstance(data, dict):
                return
            response = {'result': self.server.executor.handle(data)}
        except ControlError as error:
            response = {'error': str(error)}
        except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
            response = {'error': 'Executor could not complete the request'}
        encoded = json.dumps(response).encode() + b'\n'
        if len(encoded) > REPLY_LIMIT:
            encoded = b'{"error":"Executor response exceeds the size limit"}\n'
        with contextlib.suppress(OSError):
            self.wfile.write(encoded)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--state', required=True, type=Path)
    cli.add_argument('--socket', required=True, type=Path)
    cli.add_argument('--policy', required=True)
    cli.add_argument('--enable-development-operations', action='store_true')
    cli.add_argument('--acknowledge')
    args = cli.parse_args()
    os.umask(0o077)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    backups = args.state / 'backups'
    backups.mkdir(mode=0o700, exist_ok=True)
    with (args.state / 'executor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = Store(args.state / 'control.db')
        if args.acknowledge:
            state.acknowledge(args.acknowledge)
            return
        checked_policy(args.policy)
        service = Executor(state, Access.configured(), args.policy, backups, args.enable_development_operations)
        state.recover_interrupted()
        if args.socket.is_socket():
            args.socket.unlink()
        with socketserver.UnixStreamServer(str(args.socket), RequestHandler) as server:
            args.socket.chmod(0o660)
            server.executor = service
            stop = threading.Event()
            worker = threading.Thread(target=service.work, args=(stop,), daemon=True)
            worker.start()
            try:
                server.serve_forever()
            finally:
                stop.set()
                args.socket.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
