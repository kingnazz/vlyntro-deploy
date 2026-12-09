"""Vlyntro Deploy agent: outbound telemetry, signed command execution and a local policy.

The agent is the only component with Docker access on a managed server. It
opens every connection itself, accepts only commands signed by the pinned
controller key and addressed to this server, records each command before
acting so a redelivered or interrupted command is never run twice, and checks
a root-owned local policy that the controller cannot change.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import socket
import sqlite3
import ssl
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import collect_host
import protocol
import runtime
from control import ControlError
from protocol import Identity, ProtocolError

VERSION = '3.0.0'
REQUEST_LIMIT = 24 * 1024 * 1024
REPLY_LIMIT = 4 * 1024 * 1024
SELF_PROJECTS = {'vlyntro-deploy', 'vlyntro-deploy-access', 'vlyntro-deploy-preview'}
SELF_ACTIONS = {'backup-offsite', 'resources', 'logs', 'restore-test'}
COMPOSE_ACTIONS = {'start', 'stop', 'restart', 'redeploy', 'backup', 'archive', 'restore'}
EXTENDED_ACTIONS = {'logs', 'resources', 'release', 'backup-offsite', 'restore-test', 'migrate-inspect',
                    'migrate-export', 'migrate-import', 'migrate-activate', 'suspend', 'resume', 'delete',
                    'provision', 'route', 'job', 'go-live', 'upgrade', 'teardown', 'transfer-out', 'transfer-in', 'dns-check',
                    'restore-offsite'}
KNOWN_ACTIONS = COMPOSE_ACTIONS | EXTENDED_ACTIONS
ENVIRONMENTS = ('production', 'staging', 'development', 'protected')
HEX64 = re.compile(r'[a-f0-9]{64}')
REGISTRY = re.compile(r'[a-z0-9.-]+(?::[0-9]{1,5})?/(?:[a-z0-9._-]+/)*')
FINAL = ('succeeded', 'failed', 'needs review')


def names(values, field):
    if not isinstance(values, list) or len(values) > 40 or not all(isinstance(v, str) and runtime.NAME.fullmatch(v) for v in values):
        raise ValueError(f'Invalid {field}')
    return values


def load_policy(path, check_owner=True):
    """Read and validate the local policy. Raises ValueError on any problem."""
    path = Path(path)
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise ValueError('The agent policy must be a regular file writable only by its owner')
    if check_owner and os.geteuid() != 0 and info.st_uid == os.geteuid():
        raise ValueError('The agent policy must be owned by root so the agent cannot widen it')
    policy = json.loads(path.read_text())
    if not isinstance(policy, dict) or not protocol.AGENT_ID.fullmatch(str(policy.get('server', ''))):
        raise ValueError('The agent policy needs a valid server ID')
    if type(policy.get('operations', False)) is not bool:
        raise ValueError('operations must be true or false')
    names(policy.setdefault('shared_networks', ['vlyntro-proxy']), 'shared networks')
    projects = policy.setdefault('projects', {})
    if not isinstance(projects, dict) or len(projects) > 50:
        raise ValueError('Too many project policies')
    for name, rule in projects.items():
        if not runtime.NAME.fullmatch(name) or not isinstance(rule, dict):
            raise ValueError('Invalid project name')
        if rule.get('environment') not in ENVIRONMENTS:
            raise ValueError(f'{name}: environment must be one of {", ".join(ENVIRONMENTS)}')
        rule.setdefault('service', (rule.get('services') or ['app'])[0])
        services = names(rule.setdefault('services', [rule['service']]), 'services')
        if rule['service'] not in services:
            raise ValueError(f'{name}: the primary service must be listed in services')
        actions = rule.setdefault('actions', [])
        if not isinstance(actions, list) or set(actions) - KNOWN_ACTIONS:
            raise ValueError(f'{name}: unknown action')
        if name in SELF_PROJECTS and set(actions) - SELF_ACTIONS:
            raise ValueError(f'{name}: Deploy’s own stacks only allow backups, resources, logs and restore tests')
        files = rule.setdefault('files', [])
        if not isinstance(files, list) or len(files) > 6 or not all(isinstance(f, str) and f.startswith('/') for f in files):
            raise ValueError(f'{name}: files must be absolute paths')
        if actions and not (HEX64.fullmatch(str(rule.get('compose_fingerprint', '')))
                            or HEX64.fullmatch(str(rule.get('compose_sha256', '')))):
            raise ValueError(f'{name}: actions require a reviewed Compose fingerprint')
        for key in ('resources_file', 'release_file'):
            if key in rule and rule[key] not in files:
                raise ValueError(f'{name}: {key} must be one of the project files')
        if 'resources' in actions and 'resources_file' not in rule:
            raise ValueError(f'{name}: resource management needs a resources_file')
        if 'release' in actions and ('release_file' not in rule or not rule.get('release_services')):
            raise ValueError(f'{name}: releases need a release_file and release_services')
        if ('resources' in actions or 'release' in actions) and 'compose_fingerprint' not in rule:
            raise ValueError(f'{name}: managed overrides require compose_fingerprint')
        names(rule.setdefault('release_services', []), 'release services')
        names(rule.setdefault('singletons', []), 'singleton services')
        names(rule.setdefault('volumes', []), 'volumes')
        if set(names(rule.setdefault('hot_volumes', []), 'hot volumes')) - set(rule['volumes']):
            raise ValueError(f'{name}: hot_volumes must also be listed in volumes')
        if 'database_service' in rule and not runtime.NAME.fullmatch(str(rule['database_service'])):
            raise ValueError(f'{name}: invalid database service')
        if 'archive_image' in rule and not runtime.PINNED_IMAGE.fullmatch(str(rule['archive_image'])):
            raise ValueError(f'{name}: archive_image must be pinned by digest')
        registries = rule.setdefault('registries', [])
        if not isinstance(registries, list) or not all(isinstance(r, str) and REGISTRY.fullmatch(r) for r in registries):
            raise ValueError(f'{name}: registries must be prefixes such as ghcr.io/owner/')
        if type(rule.setdefault('logs', False)) is not bool:
            raise ValueError(f'{name}: logs must be true or false')
        rule['budget'] = str(rule.get('budget', ''))[:60]
    import backup_agent
    import instances
    instances.check_section(policy)
    backup_agent.check_section(policy)
    return policy


def digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ''


def summarize(policy):
    return {name: {'environment': rule['environment'],
                   'actions': rule['actions'] if policy['operations'] and rule['environment'] != 'protected' else [],
                   'services': rule['services'], 'logs': rule['logs'], 'budget': rule['budget'],
                   'singletons': rule['singletons'],
                   'resources_sha256': digest(rule['resources_file']) if 'resources_file' in rule else '',
                   'release_sha256': digest(rule['release_file']) if 'release_file' in rule else '',
                   **({'package': rule['package']} if 'package' in rule else {})}
            for name, rule in policy['projects'].items()}


def capabilities(policy, packaged):
    section = policy.get('packages')
    if not section or not policy['operations']:
        return {'packages': False}
    return {'packages': True, 'prefixes': section['prefixes'], 'registries': section['registries'],
            'proxy': bool(section.get('caddy')), 'max_projects': section['max_projects'], 'projects': packaged,
            'actions': sorted(section['actions']), 'backup': bool(policy.get('backup')),
            'repository_stage': section.get('repository_stage') is True and bool(section.get('caddy')),
            'repository_release': section.get('repository_release') is True and bool(section.get('caddy'))}


class State:
    """Agent identity, pinned controller key, envelope sequence and command journal."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.lock = threading.Lock()
        with self.journal() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS commands (
                id TEXT PRIMARY KEY, job TEXT NOT NULL, action TEXT NOT NULL, project TEXT NOT NULL,
                status TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER NOT NULL DEFAULT 0,
                detail TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}', reported INTEGER NOT NULL DEFAULT 0)''')
            if 'reported' not in {row[1] for row in db.execute('PRAGMA table_info(commands)')}:
                db.execute('ALTER TABLE commands ADD COLUMN reported INTEGER NOT NULL DEFAULT 0')

    @contextlib.contextmanager
    def journal(self):
        with contextlib.closing(sqlite3.connect(self.directory / 'journal.db', timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _write(self, name, data):
        target = self.directory / name
        temporary = target.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)

    def _read(self, name):
        path = self.directory / name
        return json.loads(path.read_text()) if path.exists() else None

    def identity(self):
        saved = self._read('identity.json')
        if saved is None:
            identity = Identity()
            self._write('identity.json', identity.export())
            return identity
        return Identity.load(saved)

    @property
    def controller(self):
        return self._read('controller.json')

    def pin(self, server, controller_key, controller_box_key):
        self._write('controller.json', {'server': server, 'key': controller_key, 'box_key': controller_box_key})
        self._write('sequence.json', {'seq': 0})

    def next_seq(self):
        seq = (self._read('sequence.json') or {'seq': 0})['seq'] + 1
        self._write('sequence.json', {'seq': seq})
        return seq


class UnixTransport:
    def __init__(self, path):
        self.path = path

    def request(self, message):
        data = json.dumps(message).encode() + b'\n'
        if len(data) > REQUEST_LIMIT:
            raise ControlError('Message exceeds the transport limit')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(30)
            conn.connect(self.path)
            conn.sendall(data)
            with conn.makefile('rb') as stream:
                line = stream.readline(REPLY_LIMIT + 1)
        if not line.endswith(b'\n'):
            raise ControlError('Invalid reply from the controller')
        return json.loads(line)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HttpsTransport:
    """POST to the gateway behind a Cloudflare Access service-token application."""

    def __init__(self, base, headers=None, cafile=None):
        parts = urllib.parse.urlsplit(base)
        if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.query:
            raise ValueError('The controller URL must be an HTTPS origin')
        self.base = base.rstrip('/')
        self.headers = headers or {}
        context = ssl.create_default_context(cafile=cafile)
        self.opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=context))

    def request(self, message):
        route = {'agent': '/v1/agent', 'enroll': '/v1/enroll'}[message['type']]
        body = json.dumps(message.get('envelope') or message.get('request')).encode()
        request = urllib.request.Request(self.base + route, data=body, method='POST',
                                         headers={'Content-Type': 'application/json', 'User-Agent': 'VlyntroAgent/' + VERSION,
                                                  **self.headers})
        try:
            with self.opener.open(request, timeout=30) as response:
                data = response.read(REPLY_LIMIT + 1)
        except urllib.error.HTTPError as error:
            with error:
                data = error.read(4096)
        if len(data) > REPLY_LIMIT:
            raise ControlError('Controller reply exceeds the limit')
        return json.loads(data)


def transport_for(target, headers=None, cafile=None):
    if target.startswith('unix:'):
        return UnixTransport(target[5:])
    return HttpsTransport(target, headers, cafile)


class Agent:
    def __init__(self, state, policy_path, transport, collector_config=None, work_dir=None, check_owner=True, collector=None):
        self.state = state
        self.policy_path = policy_path
        self.transport = transport
        self.collector_config = collector_config or {}
        self.work_dir = Path(work_dir or state.directory / 'work')
        self.work_dir.mkdir(mode=0o700, exist_ok=True)
        (self.work_dir / 'backups').mkdir(mode=0o700, exist_ok=True)
        self.check_owner = check_owner
        self.collector = collector
        self.identity = state.identity()
        self.send_lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.sizes, self.sizes_at = {}, 0
        self.refresh = False
        self.actions = dict.fromkeys(COMPOSE_ACTIONS, compose_action)
        self.actions['logs'] = logs_action
        import instances
        import resources
        self.actions['resources'] = resources.apply_action
        self.actions.update(instances.ACTIONS)
        import backup_agent
        self.actions.update(backup_agent.ACTIONS)
        self.packages = instances.Registry(state.directory)

    @property
    def server(self):
        pinned = self.state.controller
        if not pinned:
            raise ControlError('The agent is not enrolled')
        return pinned['server']

    def policy(self):
        """Root-owned rules plus rules for projects this agent rendered. Root-owned rules win."""
        import instances
        policy = load_policy(self.policy_path, self.check_owner)
        if policy['server'] != self.server:
            raise ValueError('The policy belongs to a different server')
        for name, rule in instances.rules(policy, self.packages).items():
            policy['projects'].setdefault(name, rule)
        return policy

    # Enrollment -------------------------------------------------------------

    def enroll(self, server, code, controller_fingerprint):
        host = {'hostname': os.uname().nodename, 'agent_version': VERSION, **collect_host.system_info(runtime=False)}
        reply = self.transport.request({'type': 'enroll', 'request': protocol.enrollment_request(self.identity, server, code, host)})
        if 'error' in reply:
            raise ControlError(reply['error'])
        result = reply['result']
        if result.get('server') != server or protocol.fingerprint(result['controller_key']) != controller_fingerprint:
            raise ControlError('The controller key does not match the fingerprint shown in the dashboard')
        self.state.pin(server, result['controller_key'], result['controller_box_key'])
        return protocol.fingerprint(self.identity.sign_public)

    # Channel ----------------------------------------------------------------

    def send(self, kind, body):
        with self.send_lock:
            envelope = protocol.seal(self.identity, self.server, self.state.next_seq(), kind, body)
            reply = self.transport.request({'type': 'agent', 'envelope': envelope})
        if 'error' in reply:
            raise ControlError(reply['error'])
        return reply['result']

    def snapshot(self):
        if self.collector:
            return self.collector()
        if time.time() - self.sizes_at > 900:
            try:
                self.sizes = collect_host.volume_sizes()
            except (OSError, ValueError, RuntimeError, KeyError):
                pass  # Sizes are optional; keep the previous values.
            self.sizes_at = time.time()
        return collect_host.collect(self.collector_config, sizes=self.sizes)

    def telemetry(self):
        policy = self.policy()
        reply = self.send('telemetry', {'snapshot': self.snapshot(), 'policy': summarize(policy),
                                        'agent': {'version': VERSION},
                                        'capabilities': capabilities(policy, len(self.packages.load()))})
        self.handle(reply.get('commands', []))

    def poll(self):
        self.handle(self.send('poll', {}).get('commands', []))

    def report(self, command, status, detail='', result=None):
        """Best effort. The journal is authoritative: a final result is resent until the controller accepts it."""
        try:
            self.send('result', {'command': command['id'], 'status': status, 'detail': detail[:500], 'result': result or {}})
        except (ControlError, OSError, ValueError):
            return False
        if status in FINAL:
            with self.state.journal() as db:
                db.execute('UPDATE commands SET reported=1 WHERE id=?', (command['id'],))
        return True

    def resend(self, horizon=7 * 86400):
        """Final results the controller never acknowledged, for example after a network drop mid-report."""
        with self.state.journal() as db:
            rows = db.execute('SELECT * FROM commands WHERE reported=0 AND finished>? AND status IN (?,?,?) ORDER BY finished LIMIT 8',
                              (int(time.time()) - horizon, *FINAL)).fetchall()
        for row in rows:
            if not self.report({'id': row['id']}, row['status'], row['detail'], json.loads(row['result'])):
                break

    def handle(self, commands):
        for command in commands[:8]:
            try:
                command = protocol.verify_command(command, self.state.controller['key'], self.server)
            except ProtocolError:
                continue  # Unsigned or misaddressed commands are dropped without acting.
            self.execute(command)

    def execute(self, command):
        with self.run_lock:
            with self.state.journal() as db:
                seen = db.execute('SELECT * FROM commands WHERE id=?', (command['id'],)).fetchone()
                if seen is None:
                    db.execute('INSERT INTO commands (id, job, action, project, status, started) VALUES (?,?,?,?,?,?)',
                               (command['id'], command['job'], command['action'], command['project'], 'started', int(time.time())))
            if seen is not None:
                if seen['status'] in FINAL:
                    return self.report(command, seen['status'], seen['detail'], json.loads(seen['result']))
                return self.finish(command, 'needs review', 'The agent restarted during this command. Check the workload.')
            self.report(command, 'started')
            point = None
            try:
                policy = self.policy()
                rule = permitted(policy, command['project'], command['action'])
                if policy.get('packages') and command['action'] != 'provision':
                    import instances
                    # A blocked recovery survives restarts: only read-only actions reach the project until an operator clears it.
                    instances.guard_recovery(policy['packages'], command['project'], command['action'])
                if command['args'].get('recovery_point'):
                    import backup_agent
                    # A recovery point first; if it cannot be taken, the change does not happen.
                    kind = backup_agent.PRE_ACTION_KINDS.get(command['action'], 'pre-deploy')
                    point = backup_agent.take(self, command, kind, field='recovery_point')
                result = self.actions[command['action']](self, command, rule) or {}
                if point:
                    result['recovery_point'] = {key: value for key, value in point.items() if key != 'detail'}
                status, detail = 'succeeded', result.pop('detail', '')
            except runtime.OutcomeUnknown as error:
                status, detail, result = 'needs review', str(error), {}
            except ControlError as error:
                status, detail, result = 'failed', str(error), {}
            except (ValueError, KeyError, TypeError) as error:
                status, detail, result = 'failed', 'Command rejected: ' + str(error)[:200], {}
            except Exception:
                status, detail, result = 'needs review', 'The agent could not verify the outcome. Check the workload.', {}
            if point and 'recovery_point' not in result:
                # The action failed after its safety point was taken: report the point so it can be restored.
                result = {'recovery_point': {key: value for key, value in point.items() if key != 'detail'}}
            self.finish(command, status, detail, result)
            if command['action'] in ('provision', 'teardown', 'route', 'go-live'):
                self.refresh = True  # Report the changed project set now rather than at the next interval.

    def finish(self, command, status, detail, result=None):
        with self.state.journal() as db:
            db.execute('UPDATE commands SET status=?, finished=?, detail=?, result=? WHERE id=?',
                       (status, int(time.time()), detail, json.dumps(result or {}), command['id']))
        self.report(command, status, detail, result)

    def run(self, stop, telemetry_every=60, poll_every=5):
        try:
            import backup_agent
            backup_agent.sweep(self)
        except OSError as error:
            print(f'agent: could not clear old backup workspaces: {error}', flush=True)
        last = 0
        while not stop.is_set():
            try:
                if time.monotonic() - last >= telemetry_every or self.refresh:
                    last, self.refresh = time.monotonic(), False
                    self.telemetry()
                    self.resend()
                else:
                    self.poll()
            except (ControlError, OSError, ValueError) as error:
                print(f'agent: {error}', flush=True)
            stop.wait(poll_every)


def permitted(policy, project, action):
    if not policy['operations']:
        raise ControlError('Operations are disabled on this server')
    if action == 'provision':
        section = policy.get('packages')
        if not section or 'provision' not in section['actions']:
            raise ControlError('Packaged instances are not enabled on this server')
        if project in policy['projects']:
            raise ControlError('A project with this name already exists on the server')
        return {}
    rule = policy['projects'].get(project)
    if rule is None or rule['environment'] == 'protected' or action not in rule['actions']:
        raise ControlError('This action is not approved in the server’s local policy')
    return rule


def compose_action(agent, command, rule):
    archive = command['args'].get('archive') if command['action'] == 'restore' else None
    result = runtime.execute(command['project'], rule, command['action'], command['job'],
                             agent.work_dir / 'backups', archive,
                             environments=('development', 'staging', 'production'), protected=SELF_PROJECTS)
    if 'backup' in result:
        result['detail'] = 'Backup ' + result['backup']
    elif 'image' in result:
        result['detail'] = result['image']
    return result


def logs_action(agent, command, rule):
    service = command['args'].get('service')
    if service is not None and not isinstance(service, str):
        raise ControlError('The service name is not valid')
    return {'logs': runtime.service_logs(command['project'], rule, service), 'service': service or rule['service'],
            'detail': 'Recent log lines captured'}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('mode', choices=('enroll', 'run', 'show-policy'))
    cli.add_argument('--state', required=True, type=Path)
    cli.add_argument('--policy', required=True, type=Path)
    cli.add_argument('--controller', required=True, help='https://agents.example.com or unix:/path/to/agent.sock')
    cli.add_argument('--collector-config', type=Path)
    cli.add_argument('--server')
    cli.add_argument('--controller-fingerprint')
    args = cli.parse_args()
    os.umask(0o077)
    headers = {}
    if os.getenv('CF_ACCESS_CLIENT_ID'):
        headers = {'CF-Access-Client-Id': os.environ['CF_ACCESS_CLIENT_ID'],
                   'CF-Access-Client-Secret': os.environ['CF_ACCESS_CLIENT_SECRET']}
    config = collect_host.read_config(args.collector_config) if args.collector_config else {}
    agent = Agent(State(args.state), args.policy, transport_for(args.controller, headers), config)
    if args.mode == 'show-policy':
        print(json.dumps(summarize(load_policy(args.policy)), indent=2))
    elif args.mode == 'enroll':
        code = os.environ.get('VLYNTRO_ENROLLMENT_CODE') or input('One-time enrollment code: ').strip()
        print('Enrolled. Agent key fingerprint:', agent.enroll(args.server, code, args.controller_fingerprint))
    else:
        agent.policy()
        stop = threading.Event()
        try:
            agent.run(stop)
        except KeyboardInterrupt:
            stop.set()


if __name__ == '__main__':
    main()
