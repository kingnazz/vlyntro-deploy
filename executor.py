"""Controller: persistent approval queue, journal and fleet coordination.

Phase 2 ran every job in-process with local Docker access. That path remains
for the existing single-host deployment (``server='local'``). Jobs for
enrolled servers are signed and handed to that server's agent instead, so in
agent mode the controller needs no Docker access at all.
"""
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

import schema
from access import Access
from control import ACTIONS, REPLY_LIMIT, REQUEST_LIMIT, ControlError
from protocol import Identity, ProtocolError
from runtime import NAME, PROTECTED, OutcomeUnknown, actions_for, checked_policy, execute, service_logs

HOST = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?')
LOCAL = 'local'
AGENT_REQUEST_LIMIT = 24 * 1024 * 1024
AGENT_REPLY_LIMIT = 24 * 1024 * 1024
VIEW_REPLY_LIMIT = 4 * 1024 * 1024
DRAFT_LIFETIME = 300


def now():
    return int(time.time())


def field(row, key, default=''):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def phrase(server, project, action):
    return f'{action.upper()} {project}' if server == LOCAL else f'{action.upper()} {project}@{server}'


class Store:
    def __init__(self, path):
        self.path = path
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            schema.migrate(db)

    @contextlib.contextmanager
    def connection(self, write=False):
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def record(db, row, event, detail=''):
        """Append to the hash-chained journal inside the caller's transaction."""
        last = db.execute('SELECT hash FROM journal ORDER BY seq DESC LIMIT 1').fetchone()
        prev = last[0] if last and last[0] else schema.GENESIS
        entry = {'id': field(row, 'id'), 'at': now(), 'actor': field(row, 'actor'), 'server': field(row, 'server', LOCAL) or LOCAL,
                 'project': field(row, 'project'), 'action': field(row, 'action'), 'event': event, 'detail': str(detail)[:500]}
        seq = db.execute('INSERT INTO journal (id, at, actor, project, action, event, detail, server, prev, hash) '
                         'VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (entry['id'], entry['at'], entry['actor'], entry['project'], entry['action'], entry['event'],
                          entry['detail'], entry['server'], prev, '')).lastrowid
        db.execute('UPDATE journal SET hash=? WHERE seq=?', (schema.chain_hash(prev, {**entry, 'seq': seq}), seq))

    def overview(self):
        with self.connection() as db:
            return {
                'jobs': [dict(row) for row in db.execute('''SELECT * FROM jobs WHERE status != 'draft'
                                                           ORDER BY updated DESC, rowid DESC LIMIT 30''')],
                'audit': [dict(row) for row in db.execute('SELECT * FROM journal ORDER BY seq DESC LIMIT 30')],
                'archives': [row[0] for row in db.execute('SELECT project FROM archives')],
                'servers': [dict(row) for row in db.execute(
                    'SELECT host, label, environment, at, status, provider, location, purpose FROM servers ORDER BY label LIMIT 50')],
                'migrations': [dict(row) for row in db.execute('SELECT * FROM migrations ORDER BY rowid DESC LIMIT 20')],
            }

    def draft(self, actor, project, action, server=LOCAL, args=None):
        job = secrets.token_hex(16)
        with self.connection(write=True) as db:
            db.execute("DELETE FROM jobs WHERE status='draft' AND created<?", (now() - DRAFT_LIFETIME,))
            if db.execute("SELECT count(*) FROM jobs WHERE actor=? AND status='draft'", (actor,)).fetchone()[0] >= 10:
                raise ControlError('Too many pending confirmations')
            db.execute('INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server, args) '
                       "VALUES (?,?,?,?,'draft',?,?,'',?,?)",
                       (job, actor, project, action, now(), now(), server, json.dumps(args or {})))
        return {'id': job, 'action': action, 'project': project, 'server': server,
                'phrase': phrase(server, project, action)}

    def confirm(self, actor, job, confirmation, permitted):
        with self.connection(write=True) as db:
            row = db.execute('SELECT * FROM jobs WHERE id=? AND actor=?', (job, actor)).fetchone()
            if row is None or str(confirmation).strip() != phrase(row['server'], row['project'], row['action']):
                raise ControlError('The typed confirmation did not match')
            permitted(row['project'], row['action'], row['server'])
            if row['status'] != 'draft':
                return job
            if row['created'] < now() - DRAFT_LIFETIME:
                raise ControlError('Confirmation expired')
            if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] >= 12:
                raise ControlError('Execution queue is full')
            try:
                db.execute("UPDATE jobs SET status='queued', updated=? WHERE id=?", (now(), job))
            except sqlite3.IntegrityError as error:
                raise ControlError('A job is active or awaiting review for this project') from error
            self.record(db, row, 'queued')
        return job

    def enqueue(self, actor, server, project, action, args, detail='', job=None):
        """Queue a job approved by the operator's own click or by a schedule they configured."""
        job = job or secrets.token_hex(16)
        with self.connection(write=True) as db:
            row = dict(id=job, actor=actor, server=server, project=project, action=action)
            try:
                db.execute('INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server, args) '
                           "VALUES (?,?,?,?,'queued',?,?,?,?,?)",
                           (job, actor, project, action, now(), now(), detail, server, json.dumps(args)))
            except sqlite3.IntegrityError:
                return None
            self.record(db, row, 'queued', detail)
        return job

    def claim(self):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY updated, rowid LIMIT 1").fetchone()
            if row is not None:
                db.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (now(), row['id']))
                self.record(db, row, 'running')
                saved = db.execute('SELECT data FROM archives WHERE project=?', (archive_key(row),)).fetchone()
                return row, json.loads(saved[0]) if saved else None
            return None

    def finish(self, row, status, detail='', result=None):
        with self.connection(write=True) as db:
            finish_archive(db, row, status, result)
            db.execute('UPDATE jobs SET status=?, updated=?, detail=?, result=? WHERE id=?',
                       (status, now(), detail, json.dumps(result or {}), row['id']))
            self.record(db, row, status, detail)

    def recover_interrupted(self):
        with self.connection(write=True) as db:
            # Local and controller-run jobs (no agent command); agent jobs are reconciled by the fleet sweep.
            rows = db.execute("SELECT * FROM jobs WHERE status='running' AND (server=? OR COALESCE(command, '')='')",
                              (LOCAL,)).fetchall()
            for row in rows:
                detail = 'Executor stopped during the action. Check the workload before acknowledging.'
                db.execute("UPDATE jobs SET status='needs review', updated=?, detail=? WHERE id=?",
                           (now(), detail, row['id']))
                self.record(db, row, 'needs review', detail)

    def acknowledge(self, job, actor='host operator'):
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND status='needs review'", (job,)).fetchone()
            if row is None:
                raise ControlError('Job is not awaiting review')
            detail = 'Reconciled by ' + actor
            db.execute("UPDATE jobs SET status='interrupted', updated=?, detail=? WHERE id=?", (now(), detail, job))
            self.record(db, row, 'acknowledged', detail)

    def register(self, actor, host, label, environment):
        if not HOST.fullmatch(host) or not 1 <= len(label) <= 60 or environment not in ('development', 'isolated'):
            raise ControlError('Enter a server ID, name and non-production environment')
        with self.connection(write=True) as db:
            if db.execute('SELECT count(*) FROM servers').fetchone()[0] >= 50:
                raise ControlError('Server registry is full')
            try:
                db.execute('INSERT INTO servers (host, label, environment, at) VALUES (?,?,?,?)', (host, label, environment, now()))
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
            db.execute('INSERT INTO migrations (id, source, destination, actor, at, updated) VALUES (?,?,?,?,?,?)',
                       (job, source, destination, actor, now(), now()))
            self.record(db, dict(id=job, actor=actor, project=source, action='migration plan'), 'draft saved')
        return job

    def verify_journal(self):
        with self.connection() as db:
            return schema.verify_chain(db)


def archive_key(row):
    server = field(row, 'server', LOCAL) or LOCAL
    return row['project'] if server == LOCAL else f'{server}/{row["project"]}'


def finish_archive(db, row, status, result):
    if status == 'succeeded' and row['action'] == 'archive':
        db.execute('INSERT OR REPLACE INTO archives (project, data, server) VALUES (?,?,?)',
                   (archive_key(row), json.dumps({'project': row['project'], **(result or {})}), field(row, 'server', LOCAL)))
    if status == 'succeeded' and row['action'] == 'restore':
        db.execute('DELETE FROM archives WHERE project=?', (archive_key(row),))


class Executor:
    def __init__(self, store, access, policy_path, backup_dir, operations=False, fleet=None, local=True):
        self.store = store
        self.access = access
        self.policy_path = policy_path
        self.backup_dir = backup_dir
        self.operations = operations
        self.fleet = fleet
        self.local = local
        # Feature modules register viewer routes, operator routes and job actions here.
        self.views = {}
        self.operator_routes = {}
        self.job_actions = {}
        self.ticks = []
        self.pumps = []
        # Observe-only: a staged controller on a restored copy of production state. It serves views only: no work
        # loop (no jobs, schedules, DNS, provider or backup calls) and no agent socket, so it can never act.
        self.observe_only = False
        if fleet is not None:
            fleet.completions.setdefault('archive', lambda db, job, status, result: finish_archive(db, job, status, result))
            fleet.completions.setdefault('restore', lambda db, job, status, result: finish_archive(db, job, status, result))

    def is_operator(self, actor):
        return actor in self.access.operators

    def local_rules(self):
        return checked_policy(self.policy_path) if self.local and self.policy_path else {}

    def remote_actions(self, server, project):
        """Actions an enrolled server's agent reports as locally approved, minus central restrictions."""
        if self.fleet is None:
            return []
        rule = self.fleet.policy(server).get(project)
        if not rule or rule['environment'] == 'protected':
            return []
        return [action for action in rule['actions'] if action in ACTIONS or action in self.job_actions]

    def permitted(self, project, action, server=LOCAL):
        if server == LOCAL:
            if not self.local or not self.operations or action not in actions_for(project, self.local_rules().get(project, {})):
                raise ControlError('This action is unavailable for the selected project')
            return
        spec = self.job_actions.get(action, {})
        if spec.get('capability'):
            # Actions on projects that do not exist yet (provisioning) are checked against server capabilities.
            spec['capability'](self, server, project)
            return
        if action not in self.remote_actions(server, project):
            raise ControlError('This action is unavailable for the selected project')
        if spec.get('check'):
            spec['check'](self, server, project)

    def handle(self, request):
        actor = self.access.identity(request.get('assertion'))
        if not actor:
            raise ControlError('Cloudflare Access identity required')
        route = request.get('route')
        operator = self.is_operator(actor)
        if self.observe_only and route != 'overview' and route not in self.views:
            raise ControlError('This is an observe-only staging controller. Make changes on production.')
        if route == 'overview':
            return self.overview(operator)
        if route in self.views:
            return self.views[route](self, actor, operator, request)
        if not operator:
            raise ControlError('Operator role required')
        value = lambda key: request[key] if isinstance(request.get(key), str) else ''
        project, action, server = value('project'), value('action'), value('server') or LOCAL
        if route == 'logs':
            return service_logs(project, self.local_rules().get(project, {}))
        if route == 'review':
            return self.review(actor, server, project, action, request.get('args') if isinstance(request.get('args'), dict) else {})
        if route == 'confirm':
            return self.store.confirm(actor, value('id'), value('confirmation'), self.permitted)
        if route == 'acknowledge':
            return self.store.acknowledge(value('id'), actor)
        if route == 'register':
            if self.fleet is None:
                return self.store.register(actor, value('host').strip(), value('label').strip(), value('environment'))
            return self.fleet.register(actor, {key: value(key) for key in
                                               ('host', 'label', 'environment', 'hostname', 'address', 'provider', 'location', 'purpose')})
        if route == 'migration' and not value('source_server'):
            if not NAME.fullmatch(project) or project not in self.local_rules():
                raise ControlError('Review the source Compose project on the host before saving a migration plan')
            return self.store.migration(actor, project, value('destination'))
        if route in self.operator_routes and not route.startswith('external:'):
            return self.operator_routes[route](self, actor, request)
        raise ControlError('Unknown executor request')

    def overview(self, operator):
        data = self.store.overview()
        rules = self.local_rules()
        data['projects'] = {
            key: {'environment': 'protected' if key in PROTECTED else rule.get('environment', 'protected'),
                  'service': rule['service'], 'logs': bool(rule.get('logs')),
                  'actions': actions_for(key, rule) if self.operations else []}
            for key, rule in rules.items()
        }
        if not operator:
            data['audit'] = []
            for job in data['jobs']:
                job.pop('actor', None)
            for project in data['projects'].values():
                project.update(actions=[], logs=False)
        return data

    def review(self, actor, server, project, action, args):
        self.permitted(project, action, server)
        spec = self.job_actions.get(action, {})
        preview = {}
        if spec.get('review'):
            args, preview = spec['review'](self, actor, server, project, args)
        elif args:
            raise ControlError('This action takes no options')
        draft = self.store.draft(actor, project, action, server, args)
        draft['preview'] = preview
        return draft

    def command_args(self, db, row, archive):
        spec = self.job_actions.get(row['action'], {})
        args = json.loads(field(row, 'args', '{}') or '{}')
        if spec.get('build'):
            args = spec['build'](self, db, row, args)
        if row['action'] == 'restore':
            args['archive'] = archive
        return args, spec.get('timeout', 900)

    def run_job(self):
        claimed = self.store.claim()
        if not claimed:
            return False
        row, archive = claimed
        server = field(row, 'server', LOCAL) or LOCAL
        try:
            if not row['actor'].startswith('system:'):
                if row['actor'] not in self.access.operators or row['updated'] < now() - 600:
                    raise ControlError('Operator authorization or queue approval expired')
            spec = self.job_actions.get(row['action'], {})
            # Policy is re-checked at execution time, not only at confirmation.
            self.permitted(row['project'], row['action'], server)
            if spec.get('controller'):
                result = spec['controller'](self, row)
                self.finish(row, 'succeeded', result.pop('detail', ''), result)
                return True
            if server != LOCAL:
                with self.store.connection(write=True) as db:
                    args, timeout = self.command_args(db, row, archive)
                    command = self.fleet.dispatch(db, row, args, timeout=timeout)
                    db.execute("UPDATE jobs SET status='dispatched', command=?, updated=?, detail=? WHERE id=?",
                               (command, now(), 'Waiting for the agent', row['id']))
                    self.store.record(db, row, 'dispatched', 'Command ' + command[:8])
                return True
            if archive is not None and row['action'] != 'restore':
                raise ControlError('Restore the archived service before requesting another action')
            rule = self.local_rules()[row['project']]
            result = execute(row['project'], rule, row['action'], row['id'], self.backup_dir, archive)
        except OutcomeUnknown as error:
            self.finish(row, 'needs review', str(error))
        except ControlError as error:
            self.finish(row, 'failed', str(error))
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            self.finish(row, 'needs review', 'The executor could not verify the outcome. Check the workload.')
        except Exception as error:  # noqa: BLE001 - one bad job must never stop every later job.
            self.finish(row, 'needs review', f'Unexpected {type(error).__name__}. Check the workload before acknowledging.')
        else:
            detail = 'Backup ' + result['backup'] if 'backup' in result else result.get('image', '')
            self.finish(row, 'succeeded', detail, result)
        return True

    def finish(self, row, status, detail='', result=None):
        """Finish a job the controller resolved itself and tell observers, as agent results do."""
        self.store.finish(row, status, detail, result)
        if self.fleet is not None and self.fleet.observers:
            with self.store.connection(write=True) as db:
                job = db.execute('SELECT * FROM jobs WHERE id=?', (row['id'],)).fetchone()
                for observer in self.fleet.observers:
                    observer(db, job, status, result or {})

    def tick(self):
        """Periodic housekeeping: command expiry, schedules, rollups, alerts."""
        if self.fleet is not None:
            self.fleet.sweep()
        for task in self.ticks:
            task(self)

    def work(self, stop, tick_every=30):
        last_tick = 0
        while not stop.is_set():
            if time.monotonic() - last_tick >= tick_every:
                last_tick = time.monotonic()
                try:
                    self.tick()
                except (OSError, ValueError, sqlite3.Error, ControlError) as error:
                    print(f'controller tick failed: {type(error).__name__}', flush=True)
            try:
                busy = self.run_job()
            except Exception as error:  # noqa: BLE001 - the worker thread must survive anything.
                print(f'controller job loop failed: {type(error).__name__}', flush=True)
                busy = False
            if not busy:
                self.pump()
                stop.wait(1)

    def pump(self):
        """Cheap per-iteration steps that advance multi-stage plans."""
        for step in self.pumps:
            try:
                step(self)
            except Exception as error:  # noqa: BLE001 - one plan's defect must not stop the others.
                print(f'controller pump failed: {type(error).__name__}: {str(error)[:120]}', flush=True)

    def agent_request(self, message):
        """Messages from agents and the gateway. Never carries an operator identity."""
        kind = message.get('type')
        if self.fleet is None:
            raise ControlError('Fleet management is not enabled')
        if kind == 'agent':
            return self.fleet.receive(message.get('envelope'))
        if kind == 'enroll':
            return self.fleet.enroll(message.get('request'))
        if kind in self.operator_routes and kind.startswith('external:'):
            return self.operator_routes[kind](self, None, message)
        raise ControlError('Unknown agent request')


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
        if len(encoded) > max(REPLY_LIMIT, VIEW_REPLY_LIMIT):
            encoded = b'{"error":"Executor response exceeds the size limit"}\n'
        with contextlib.suppress(OSError):
            self.wfile.write(encoded)


class AgentRequestHandler(socketserver.StreamRequestHandler):
    timeout = 30

    def handle(self):
        try:
            line = self.rfile.readline(AGENT_REQUEST_LIMIT + 1)
            if len(line) > AGENT_REQUEST_LIMIT or not line.endswith(b'\n'):
                return
            data = json.loads(line)
            if not isinstance(data, dict):
                return
            response = {'result': self.server.executor.agent_request(data)}
        except ProtocolError:
            response = {'error': 'Rejected'}
        except ControlError as error:
            response = {'error': str(error)}
        except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
            response = {'error': 'Rejected'}
        encoded = json.dumps(response).encode() + b'\n'
        if len(encoded) > AGENT_REPLY_LIMIT:
            encoded = b'{"error":"Reply exceeds the size limit"}\n'
        with contextlib.suppress(OSError):
            self.wfile.write(encoded)


class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def controller_identity(path):
    """Load or create the controller's signing and encryption keys (mode 0600)."""
    path = Path(path)
    if path.exists():
        return Identity.load(json.loads(path.read_text()))
    identity = Identity()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(identity.export(), stream)
        stream.flush()
        os.fsync(stream.fileno())
    return identity


def build(state_dir, access, policy, backups, operations, local=True):
    """Assemble the controller and its feature modules."""
    import features
    from fleet import Fleet
    from metrics import Metrics

    store = Store(state_dir / 'control.db')
    fleet = Fleet(store, Metrics(state_dir / 'metrics.db'), controller_identity(state_dir / 'controller-identity.json'))
    service = Executor(store, access, policy, backups, operations, fleet, local)
    features.install(service, state_dir)
    return service


def serve(path, handler, executor):
    path = Path(path)
    if path.is_socket():
        path.unlink()
    server = ThreadingUnixServer(str(path), handler)
    path.chmod(0o660)
    server.executor = executor
    return server


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--state', required=True, type=Path)
    cli.add_argument('--socket', required=True, type=Path)
    cli.add_argument('--policy', help='Phase 2 local project policy for in-process execution')
    cli.add_argument('--agent-socket', type=Path, help='Socket for agents and the gateway; enables fleet mode')
    cli.add_argument('--enable-development-operations', action='store_true')
    cli.add_argument('--acknowledge')
    cli.add_argument('--observe-only', action='store_true',
                     help='Serve views from restored state for staging acceptance; refuse every change and never act')
    args = cli.parse_args()
    if args.observe_only and (args.agent_socket or args.policy or args.enable_development_operations or args.acknowledge):
        cli.error('--observe-only serves views only: it takes no agent socket, policy, operations or acknowledgement')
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
        if args.policy:
            checked_policy(args.policy)
        access = Access.configured()
        if args.agent_socket or args.observe_only:
            service = build(args.state, access, args.policy, backups, args.enable_development_operations, bool(args.policy))
        else:
            service = Executor(state, access, args.policy, backups, args.enable_development_operations)
        service.observe_only = args.observe_only
        if not args.observe_only:
            state.recover_interrupted()
        servers = [serve(args.socket, RequestHandler, service)]
        if args.agent_socket:
            servers.append(serve(args.agent_socket, AgentRequestHandler, service))
        stop = threading.Event()
        threads = [] if args.observe_only else [threading.Thread(target=service.work, args=(stop,), daemon=True)]
        threads += [threading.Thread(target=server.serve_forever, daemon=True) for server in servers[1:]]
        for thread in threads:
            thread.start()
        try:
            servers[0].serve_forever()
        finally:
            stop.set()
            for server in servers:
                server.server_close()
            args.socket.unlink(missing_ok=True)
            if args.agent_socket:
                args.agent_socket.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
