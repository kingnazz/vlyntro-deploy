"""Controller side of the fleet: registry, enrollment, signed agent channel and command queue."""
import ipaddress
import json
import re
import time

import protocol
from control import ControlError
from inventory import validate_snapshot
from protocol import ProtocolError

SERVER_ID = protocol.AGENT_ID
HOSTNAME = re.compile(r'(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*')
ENVIRONMENTS = ('production', 'staging', 'development', 'isolated')
COMPOSE_ATTACHMENT = 'compose'
ARCARC_ATTACHMENT = 'arcarchive-native'
ATTACHMENTS = (COMPOSE_ATTACHMENT, ARCARC_ATTACHMENT)
POLICY_ENVIRONMENTS = ('production', 'staging', 'development', 'protected')
ONLINE_WINDOW = 180
STALE_WINDOW = 900
CODE_LIFETIME = 3600
DELIVERY_BATCH = 4
TELEMETRY_LIMIT = 4 * 1024 * 1024
RESULT_LIMIT = 256 * 1024
FINAL = ('succeeded', 'failed', 'needs review')
# Words used by console routes under /servers/.
RESERVED = ('new', 'purchases', 'controller', 'local')


def now():
    return int(time.time())


def text(value, limit, pattern=None, required=True, label='This field'):
    value = value.strip() if isinstance(value, str) else ''
    if required and not value:
        raise ControlError(f'{label} is required')
    if len(value) > limit:
        raise ControlError(f'{label} must be at most {limit} characters')
    if value and pattern and not pattern.fullmatch(value):
        raise ControlError(f'{label} may only use lowercase letters, digits and hyphens' if pattern is SERVER_ID
                           else f'{label} is not a valid name')
    return value


def check_attachment_address(db, address, attachment, host):
    if not address:
        return

    def normalize(value):
        parsed = ipaddress.ip_address(value)
        return getattr(parsed, 'ipv4_mapped', None) or parsed

    # Compare literal addresses, including IPv4-mapped IPv6 aliases.
    normalized = normalize(address)
    for row in db.execute("SELECT address, attachment_mode FROM servers WHERE address != '' AND host != ?", (host,)):
        if attachment == ARCARC_ATTACHMENT or row['attachment_mode'] == ARCARC_ATTACHMENT:
            if normalize(row['address']) == normalized:
                raise ControlError('A native ArcArchive attachment cannot share an address with another server entry.')


def check_attachment_hostname(db, hostname, host):
    if hostname and db.execute('SELECT 1 FROM arcarchive_intakes WHERE customer_hostname=? AND server!=?',
                               (hostname.lower(), host)).fetchone():
        raise ControlError('That hostname is already recorded for a native ArcArchive attachment.')


def presence(row, at=None):
    at = at if at is not None else now()
    if row['status'] == 'revoked':
        return 'revoked'
    if row.get('attachment_mode') == ARCARC_ATTACHMENT:
        return 'registered only'
    if row['status'] != 'enrolled':
        return 'pending enrollment'
    if not row['last_seen']:
        return 'awaiting first report'
    age = at - row['last_seen']
    return 'online' if age <= ONLINE_WINDOW else 'stale' if age <= STALE_WINDOW else 'offline'


def check_policy_summary(policy):
    """Validate what an agent reports about its local policy. It never widens controller rules."""
    if not isinstance(policy, dict) or len(policy) > 100:
        raise ProtocolError('Invalid policy summary')
    clean = {}
    for name, rule in policy.items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}', name) or not isinstance(rule, dict):
            raise ProtocolError('Invalid policy summary')
        actions = rule.get('actions', [])
        services = rule.get('services', [])
        if (rule.get('environment') not in POLICY_ENVIRONMENTS or not isinstance(actions, list)
                or not isinstance(services, list) or len(actions) > 40 or len(services) > 40
                or not all(isinstance(item, str) and len(item) <= 64 for item in actions + services)):
            raise ProtocolError('Invalid policy summary')
        clean[name] = {'environment': rule['environment'], 'actions': sorted(set(actions)), 'services': services,
                       'logs': rule.get('logs') is True, 'budget': str(rule.get('budget', ''))[:60],
                       'singletons': [item for item in rule.get('singletons', []) if isinstance(item, str)][:20],
                       **{key: rule[key] if re.fullmatch('[a-f0-9]{64}', str(rule.get(key, ''))) else ''
                          for key in ('resources_sha256', 'release_sha256')}}
        package = rule.get('package')
        if isinstance(package, dict):
            clean[name]['package'] = {key: str(package.get(key, ''))[:60] for key in ('name', 'version', 'profile')}
    return clean


def check_capabilities(value):
    if not isinstance(value, dict) or value.get('packages') is not True:
        return {'packages': False}
    lists = {key: [str(item)[:80] for item in value.get(key, [])][:20] for key in ('prefixes', 'registries', 'actions')
             if isinstance(value.get(key), list)}
    return {'packages': True, **lists, 'proxy': value.get('proxy') is True, 'backup': value.get('backup') is True,
            **{key: value[key] for key in ('max_projects', 'projects') if type(value.get(key)) is int}}


def points(snapshot, previous=None):
    """Extract metric points from a validated snapshot and the previous sample."""
    out = []
    resources = snapshot.get('resources', {})
    out += [('host', 'cpu', resources.get('cpu_percent')), ('host', 'mem_used', resources.get('memory_used')),
            ('host', 'mem_total', resources.get('memory_total')), ('host', 'swap_used', resources.get('swap_used')),
            ('host', 'load1', (resources.get('load') or [None])[0])]
    root = next((disk for disk in snapshot.get('disks', []) if disk.get('path') == '/'), None)
    if root:
        out += [('host', 'disk_used', root.get('used')), ('host', 'disk_total', root.get('total'))]
    network, earlier = snapshot.get('network', {}), (previous or {}).get('network', {})
    elapsed = (previous or {}).get('elapsed')
    if isinstance(network, dict) and isinstance(earlier, dict) and elapsed:
        for key in ('rx_bytes', 'tx_bytes'):
            current, before = network.get(key), earlier.get(key)
            if isinstance(current, int) and isinstance(before, int) and current >= before:
                out.append(('host', 'net_' + key[:2], (current - before) / elapsed))
    projects = {}
    for row in snapshot.get('containers', []):
        if row.get('state') != 'running':
            continue
        scope = 'c:' + str(row.get('name', ''))[:128]
        for metric, key in (('cpu', 'cpu_percent'), ('mem', 'memory_bytes'), ('pids', 'pids'),
                            ('mem_limit', 'memory_limit'), ('restarts', 'restart_count')):
            out.append((scope, metric, row.get(key)))
        if row.get('project'):
            total = projects.setdefault(row['project'], {'cpu': 0.0, 'mem': 0})
            total['cpu'] += row.get('cpu_percent') or 0
            total['mem'] += row.get('memory_bytes') or 0
    for name, total in projects.items():
        out += [('p:' + name, 'cpu', total['cpu']), ('p:' + name, 'mem', total['mem'])]
    for volume in snapshot.get('volumes', []):
        if isinstance(volume.get('size'), int):
            out.append(('v:' + str(volume.get('name', ''))[:128], 'size', volume['size']))
    return [point for point in out if point[2] is not None]


class Fleet:
    def __init__(self, store, metrics, identity):
        self.store = store
        self.metrics = metrics
        self.identity = identity
        self.telemetry_hooks = []
        self.completions = {}
        self.observers = []

    @property
    def fingerprint(self):
        return protocol.fingerprint(self.identity.sign_public)

    # Registry -------------------------------------------------------------

    def register(self, actor, fields):
        host = text(fields.get('host'), 63, SERVER_ID, label='Server ID')
        if host in RESERVED:
            raise ControlError('That server ID is reserved. Choose another.')
        label = text(fields.get('label'), 60, label='Display name')
        environment = fields.get('environment')
        if environment not in ENVIRONMENTS:
            raise ControlError('Choose a server environment')
        attachment = fields.get('attachment_mode', '') or COMPOSE_ATTACHMENT
        if attachment not in ATTACHMENTS:
            raise ControlError('Choose a valid server attachment mode')
        hostname = text(fields.get('hostname', ''), 253, HOSTNAME, required=False, label='Hostname')
        address = text(fields.get('address', ''), 45, required=False)
        if attachment == ARCARC_ATTACHMENT and (environment != 'isolated' or not address):
            raise ControlError('ArcArchive registration requires an isolated test VPS and its public IP address')
        if address:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as error:
                raise ControlError('Enter a valid IPv4 or IPv6 address, or leave it empty') from error
            if parsed.is_loopback or parsed.is_unspecified or parsed.is_multicast:
                raise ControlError('Enter the server’s routable address')
            if attachment == ARCARC_ATTACHMENT and (parsed.version != 4 or not parsed.is_global):
                raise ControlError('ArcArchive registration requires a public IPv4 VPS address')
        details = [text(fields.get(key, ''), limit, required=False) for key, limit in
                   (('provider', 40), ('location', 60), ('purpose', 160))]
        with self.store.connection(write=True) as db:
            if db.execute('SELECT count(*) FROM servers').fetchone()[0] >= 50:
                raise ControlError('Server registry is full')
            if db.execute('SELECT 1 FROM servers WHERE host=?', (host,)).fetchone():
                raise ControlError('Server ID already registered')
            if attachment == ARCARC_ATTACHMENT and (
                    db.execute('SELECT 1 FROM onboarding WHERE server=?', (host,)).fetchone()
                    or db.execute('SELECT 1 FROM provisions WHERE host=?', (host,)).fetchone()):
                raise ControlError('Choose a fresh server ID with no previous bootstrap or purchase.')
            check_attachment_address(db, address, attachment, host)
            check_attachment_hostname(db, hostname, host)
            db.execute('''INSERT INTO servers (host, label, environment, at, hostname, address, provider,
                          location, purpose, status, attachment_mode) VALUES (?,?,?,?,?,?,?,?,?,'pending',?)''',
                       (host, label, environment, now(), hostname, address, *details, attachment))
            self.store.record(db, dict(id=host, actor=actor, server=host, project=host, action='register'),
                              'registered only' if attachment == ARCARC_ATTACHMENT else 'pending enrollment',
                              f'{environment} · {details[0] or "provider not set"} · {attachment}')
        return host

    def update(self, actor, fields):
        """Edit registration details, e.g. the address the provider sends after purchase."""
        host = text(fields.get('host'), 63, SERVER_ID)
        changes = {}
        if fields.get('address'):
            address = text(fields.get('address'), 45)
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as error:
                raise ControlError('Enter a valid IPv4 or IPv6 address') from error
            if parsed.is_loopback or parsed.is_unspecified or parsed.is_multicast:
                raise ControlError('Enter the server’s routable address')
            changes['address'] = address
        if fields.get('hostname'):
            changes['hostname'] = text(fields.get('hostname'), 253, HOSTNAME)
        for key, limit in (('label', 60), ('provider', 40), ('location', 60), ('purpose', 160)):
            if fields.get(key):
                changes[key] = text(fields.get(key), limit)
        if not changes:
            raise ControlError('Nothing to update')
        with self.store.connection(write=True) as db:
            if 'address' in changes:
                registered = db.execute('SELECT attachment_mode, address FROM servers WHERE host=?', (host,)).fetchone()
                if registered is None:
                    raise ControlError('Server not found')
                if registered['attachment_mode'] == ARCARC_ATTACHMENT and changes['address'] != registered['address']:
                    raise ControlError('The native attachment address is fixed; register the correct isolated VPS separately.')
                check_attachment_address(db, changes['address'], registered['attachment_mode'], host)
            check_attachment_hostname(db, changes.get('hostname'), host)
            if db.execute(f'UPDATE servers SET {", ".join(f"{key}=?" for key in changes)} WHERE host=?',
                          (*changes.values(), host)).rowcount != 1:
                raise ControlError('Server not found')
            self.store.record(db, dict(id=host, actor=actor, server=host, project=host, action='server details'),
                              'updated', ', '.join(f'{key}={value}' for key, value in changes.items()))
        return host

    def issue_code(self, actor, host):
        code = protocol.enrollment_code()
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT status, attachment_mode FROM servers WHERE host=?', (host,)).fetchone()
            if row is None or row['status'] == 'enrolled':
                raise ControlError('Enrollment codes are available for registered, unenrolled servers')
            if row['attachment_mode'] != COMPOSE_ATTACHMENT:
                raise ControlError('The standard Deploy agent cannot enroll on a native ArcArchive attachment.')
            db.execute("UPDATE servers SET verifier=?, code_expires=?, status='pending' WHERE host=?",
                       (protocol.code_verifier(code), now() + CODE_LIFETIME, host))
            self.store.record(db, dict(id=host, actor=actor, server=host, project=host, action='enrollment code'),
                              'issued', 'One-time code valid for one hour')
        return {'server': host, 'code': code, 'expires': now() + CODE_LIFETIME,
                'controller_fingerprint': self.fingerprint, 'controller_key': self.identity.sign_public}

    def enroll(self, request):
        agent = protocol.peek_agent(request)
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT * FROM servers WHERE host=?', (agent,)).fetchone()
            if (row is None or row['status'] != 'pending' or row['attachment_mode'] != COMPOSE_ATTACHMENT
                    or not row['verifier'] or row['code_expires'] < now()):
                raise ProtocolError('Enrollment is not open for this server')
            protocol.open_enrollment(request, row['verifier'])
            if db.execute('SELECT 1 FROM servers WHERE sign_key=?', (request['sign_key'],)).fetchone():
                raise ProtocolError('Agent key is already enrolled')
            # Single use: the verifier is cleared in the same transaction.
            # Presence starts at the first signed report, not at enrollment.
            db.execute('''UPDATE servers SET status='enrolled', sign_key=?, box_key=?, verifier='', code_expires=0,
                          enrolled=?, last_seen=0, last_seq=0 WHERE host=?''',
                       (request['sign_key'], request['box_key'], now(), agent))
            self.store.record(db, dict(id=agent, actor='agent:' + agent, server=agent, project=agent, action='enroll'),
                              'enrolled', 'Agent key ' + protocol.fingerprint(request['sign_key']))
        return {'server': agent, 'controller_key': self.identity.sign_public, 'controller_box_key': self.identity.box_public}

    def revoke(self, actor, host):
        with self.store.connection(write=True) as db:
            if db.execute("UPDATE servers SET status='revoked', verifier='' WHERE host=? AND status!='revoked'",
                          (host,)).rowcount != 1:
                raise ControlError('Server is not registered or already revoked')
            db.execute("UPDATE commands SET status='cancelled', finished=? WHERE server=? AND status IN ('pending','delivered')",
                       (now(), host))
            self.store.record(db, dict(id=host, actor=actor, server=host, project=host, action='revoke'),
                              'revoked', 'Agent key rejected from now on')

    def remove(self, actor, host):
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT status FROM servers WHERE host=?', (host,)).fetchone()
            if row is None or row['status'] == 'enrolled':
                raise ControlError('Revoke the server before removing it')
            if db.execute("SELECT 1 FROM jobs WHERE server=? AND status IN ('queued','dispatched','running','needs review')",
                          (host,)).fetchone():
                raise ControlError('Resolve this server’s active jobs first')
            for table, column in (('arcarchive_intakes', 'server'), ('servers', 'host'), ('telemetry', 'server'), ('commands', 'server')):
                db.execute(f'DELETE FROM {table} WHERE {column}=?', (host,))
            self.store.record(db, dict(id=host, actor=actor, server=host, project=host, action='remove server'),
                              'removed', 'Registry entry, telemetry and command history removed')
        self.metrics.drop_server(host)

    def servers(self):
        with self.store.connection() as db:
            rows = [dict(row) for row in db.execute('''SELECT servers.*,
                EXISTS(SELECT 1 FROM arcarchive_intakes WHERE server=servers.host) AS arcarchive_intake_saved
                FROM servers ORDER BY label LIMIT 50''')]
            latest = {row['server']: row['at'] for row in db.execute('SELECT server, at FROM telemetry')}
        at = now()
        for row in rows:
            row['presence'] = presence(row, at)
            row['telemetry_at'] = latest.get(row['host'], 0)
            row['key_fingerprint'] = protocol.fingerprint(row['sign_key']) if row['sign_key'] else ''
            for secret in ('verifier', 'sign_key', 'box_key'):
                row.pop(secret, None)
        return rows

    def snapshot(self, host):
        with self.store.connection() as db:
            row = db.execute('SELECT at, data, policy FROM telemetry WHERE server=?', (host,)).fetchone()
        if row is None:
            return None, {}, 0
        return json.loads(row['data']), json.loads(row['policy']), row['at']

    def policy(self, host):
        return self.snapshot(host)[1]

    def capabilities(self, host):
        with self.store.connection() as db:
            row = db.execute('SELECT capabilities FROM telemetry WHERE server=?', (host,)).fetchone()
        return json.loads(row[0]) if row else {'packages': False}

    # Agent channel ----------------------------------------------------------

    def receive(self, envelope):
        agent = protocol.peek_agent(envelope)
        with self.store.connection(write=True) as db:
            row = db.execute('SELECT status, sign_key, last_seq FROM servers WHERE host=?', (agent,)).fetchone()
            if row is None or row['status'] != 'enrolled':
                raise ProtocolError('Agent is not enrolled')
            protocol.open_envelope(envelope, row['sign_key'], row['last_seq'])
            db.execute('UPDATE servers SET last_seq=?, last_seen=? WHERE host=?', (envelope['seq'], now(), agent))
        kind, body = envelope['kind'], envelope['body']
        if kind == 'telemetry':
            self.ingest(agent, body)
        elif kind == 'result':
            self.result(agent, body)
            return {'ok': True}
        elif kind in ('blob-put', 'blob-get'):
            handler = self.completions.get(kind)
            if not handler:
                raise ControlError('Relay storage is not configured')
            return handler(agent, body)
        return {'commands': self.deliver(agent)}

    def ingest(self, agent, body):
        snapshot, policy = body.get('snapshot'), body.get('policy', {})
        version = body.get('agent', {}).get('version', '') if isinstance(body.get('agent'), dict) else ''
        validate_snapshot(snapshot)
        policy = check_policy_summary(policy)
        capabilities = check_capabilities(body.get('capabilities', {}))
        encoded = json.dumps(snapshot, separators=(',', ':'))
        if len(encoded) > TELEMETRY_LIMIT:
            raise ProtocolError('Telemetry exceeds the size limit')
        collected = now()
        with self.store.connection(write=True) as db:
            earlier = db.execute('SELECT at, data FROM telemetry WHERE server=?', (agent,)).fetchone()
            previous = {}
            if earlier:
                old = json.loads(earlier['data'])
                previous = {'network': old.get('network', {}), 'elapsed': max(1, collected - earlier['at'])}
            db.execute('INSERT OR REPLACE INTO telemetry VALUES (?,?,?,?,?,?)',
                       (agent, collected, encoded, json.dumps(policy), json.dumps(previous), json.dumps(capabilities)))
            db.execute('UPDATE servers SET agent_version=? WHERE host=?', (str(version)[:32], agent))
        self.metrics.record(agent, collected, points(snapshot, previous))
        for hook in self.telemetry_hooks:
            hook(agent, snapshot, policy, collected)

    def deliver(self, agent):
        with self.store.connection(write=True) as db:
            rows = db.execute('''SELECT id, payload FROM commands WHERE server=? AND status IN ('pending','delivered')
                                 AND expires >= ? ORDER BY created LIMIT ?''', (agent, now(), DELIVERY_BATCH)).fetchall()
            for row in rows:
                db.execute("UPDATE commands SET status='delivered', delivered=? WHERE id=? AND status='pending'",
                           (now(), row['id']))
        return [json.loads(row['payload']) for row in rows]

    def dispatch(self, db, job, args, timeout=900, lifetime=600):
        """Queue a signed command for the job's server inside the caller's transaction."""
        server = db.execute('SELECT status FROM servers WHERE host=?', (job['server'],)).fetchone()
        if server is None or server['status'] != 'enrolled':
            raise ControlError('The target server is not enrolled')
        command = protocol.sign_command(self.identity, job['server'], job['id'], job['action'], job['project'],
                                        args, lifetime=lifetime)
        db.execute('INSERT INTO commands (id, server, job, action, project, payload, status, created, expires, timeout) '
                   "VALUES (?,?,?,?,?,?,'pending',?,?,?)",
                   (command['id'], job['server'], job['id'], job['action'], job['project'], json.dumps(command),
                    command['issued'], command['expires'], timeout))
        return command['id']

    def result(self, agent, body):
        if not isinstance(body, dict) or body.get('status') not in ('started', *FINAL):
            raise ProtocolError('Invalid result')
        detail = str(body.get('detail', ''))[:500]
        payload = body.get('result', {})
        if not isinstance(payload, dict) or len(json.dumps(payload)) > RESULT_LIMIT:
            raise ProtocolError('Invalid result')
        status = body['status']
        with self.store.connection(write=True) as db:
            command = db.execute('SELECT * FROM commands WHERE id=? AND server=?', (str(body.get('command')), agent)).fetchone()
            if command is None:
                raise ProtocolError('Unknown command')
            job = db.execute('SELECT * FROM jobs WHERE id=?', (command['job'],)).fetchone()
            late = (command['status'] == 'needs review' and status in ('succeeded', 'failed') and job is not None
                    and job['status'] == 'needs review' and job['command'] == command['id'])
            if late:
                # The agent was out of touch, not wrong: its journal outcome replaces the sweep's guess.
                db.execute('UPDATE commands SET status=?, finished=? WHERE id=?', (status, now(), command['id']))
                db.execute('UPDATE jobs SET status=?, updated=?, detail=?, result=? WHERE id=?',
                           (status, now(), 'Reported late: ' + detail, json.dumps(payload), job['id']))
                self.store.record(db, job, status, 'Agent reported the outcome late: ' + detail)
                self._completed(db, job, status, payload)
                return
            if command['status'] in FINAL or command['status'] == 'cancelled':
                return  # Duplicate report after redelivery.
            if status == 'started':
                db.execute("UPDATE commands SET status='started' WHERE id=?", (command['id'],))
                if job and job['status'] == 'dispatched':
                    db.execute("UPDATE jobs SET status='running', updated=? WHERE id=?", (now(), job['id']))
                    self.store.record(db, job, 'running', 'Agent started the command')
                return
            db.execute('UPDATE commands SET status=?, finished=? WHERE id=?', (status, now(), command['id']))
            if job and job['status'] in ('dispatched', 'running'):
                db.execute('UPDATE jobs SET status=?, updated=?, detail=?, result=? WHERE id=?',
                           (status, now(), detail, json.dumps(payload), job['id']))
                self.store.record(db, job, status, detail)
                self._completed(db, job, status, payload)

    def _completed(self, db, job, status, payload):
        hook = self.completions.get(job['action'])
        if hook:
            hook(db, job, status, payload)
        for observer in self.observers:
            observer(db, job, status, payload)

    def sweep(self, at=None):
        """Fail undelivered commands and hold silent ones for review."""
        at = at if at is not None else now()
        with self.store.connection(write=True) as db:
            for command in db.execute('SELECT * FROM commands WHERE status IN (\'pending\',\'delivered\',\'started\')').fetchall():
                if command['status'] in ('pending', 'delivered') and command['expires'] < at:
                    status, detail = 'failed', 'The agent did not collect the command before it expired'
                    if command['status'] == 'delivered':
                        status, detail = 'needs review', 'The agent received the command but never confirmed it. Check the server.'
                elif command['status'] == 'started' and command['created'] + command['timeout'] < at:
                    status, detail = 'needs review', 'The agent stopped reporting progress. Check the workload before acknowledging.'
                else:
                    continue
                db.execute('UPDATE commands SET status=?, finished=? WHERE id=?', (status, at, command['id']))
                job = db.execute('SELECT * FROM jobs WHERE id=?', (command['job'],)).fetchone()
                if job and job['status'] in ('dispatched', 'running'):
                    db.execute('UPDATE jobs SET status=?, updated=?, detail=? WHERE id=?', (status, at, detail, job['id']))
                    self.store.record(db, job, status, detail)
                    hook = self.completions.get(job['action'])
                    if hook:
                        hook(db, job, status, {})
                    for observer in self.observers:
                        observer(db, job, status, {})
