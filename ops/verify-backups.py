#!/usr/bin/env python3
"""Phase 4 acceptance: offsite backups and disaster recovery on disposable infrastructure.

A disposable "Synology" (the Vlyntro backup server image: append-only rest-server, maintenance listener and
registrar), an S3-compatible secondary (moto), a controller and three disposable customer servers on one
Docker daemon. Everything uses synthetic data; nothing outside this run is touched.

Proves: automatic protection at provisioning; scheduled, manual, pre-migration, pre-deploy and pre-restore
recovery points; isolated restore tests with exact row counts; in-place restore; retention by explicit
snapshot IDs with unexpected snapshots reported; secondary copies; failure notifications; controller
self-backup and restore; full recovery onto a new server with credential rotation; and that a compromised
customer server can neither read another customer's backups nor delete its own recovery points.
"""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('phase3', ROOT / 'ops' / 'verify-demo-to-production.py')
phase3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase3)
sh, wait, step, ensure, digest, Run = phase3.sh, phase3.wait, phase3.step, phase3.ensure, phase3.digest, phase3.Run

import agent as agent_module  # noqa: E402
import backup_agent  # noqa: E402
import backup_registrar  # noqa: E402
import backups  # noqa: E402
import executor  # noqa: E402
import instances  # noqa: E402
import lifecycle  # noqa: E402
import package  # noqa: E402
import protocol  # noqa: E402
import runtime  # noqa: E402
from control import ControlError  # noqa: E402

OP = phase3.OP
SUFFIX = phase3.SUFFIX
RESTIC = 'restic/restic:0.18.1'
NETWORK = f'vlyntro-backup-{SUFFIX}'


class Hooks(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        Hooks.received.append((self.headers.get('Vlyntro-Signature', ''), body))
        self.send_response(204)
        self.end_headers()


def images(run):
    built = phase3.prepare_images(run)
    ensure(RESTIC)
    built['restic'] = digest(RESTIC)
    base = os.environ.get('BACKUP_SERVER_BASE')
    network = ['--network', os.environ['BUILD_NETWORK']] if os.environ.get('BUILD_NETWORK') else []
    sh('docker', 'build', '-q', *network, *(['--build-arg', f'BASE={base}'] if base else []), '-f', str(ROOT / 'ops/synology/Dockerfile'),
       '-t', f'vlyntro-backup-server:{SUFFIX}', str(ROOT))
    run.cleanup.append(lambda: sh('docker', 'image', 'rm', f'vlyntro-backup-server:{SUFFIX}', check=False))
    return built


def restic_binary(base):
    container = sh('docker', 'create', RESTIC)
    target = base / 'restic'
    sh('docker', 'cp', '-q', f'{container}:/usr/bin/restic', str(target))
    sh('docker', 'rm', container)
    os.environ['RESTIC_BINARY'] = str(target)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def start_secondary(run, base):
    moto = os.environ.get('MOTO_SERVER') or shutil.which('moto_server')
    if not moto:
        raise AssertionError('moto_server is required for the S3-compatible secondary (pip install "moto[server]")')
    port = free_port()
    process = subprocess.Popen([moto, '-H', '127.0.0.1', '-p', str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run.cleanup.append(process.terminate)
    wait('S3-compatible secondary', lambda: subprocess.run(['curl', '-s', '--noproxy', '*', f'http://127.0.0.1:{port}/'],
                                                           capture_output=True).returncode == 0, 30)
    return f's3:http://127.0.0.1:{port}/vlyntro-secondary'


def restic_as(credentials, args, mounts=(), check=False):
    """Run restic in a container with a server's credentials, as a compromised server could."""
    folder = Path(tempfile.mkdtemp())
    (folder / 'repository').write_text(credentials['repository'])
    (folder / 'password').write_text(credentials['password'])
    command = ['docker', 'run', '--rm', '--network', NETWORK, '-v', f'{folder}:/run/creds:ro', *mounts, RESTIC,
               '--repository-file', '/run/creds/repository', '--password-file', '/run/creds/password', '--no-cache', *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    shutil.rmtree(folder)
    if check and result.returncode:
        raise AssertionError(result.stderr[-400:])
    return result


def curl_status(*args):
    output = sh('docker', 'run', '--rm', '--network', NETWORK, 'curlimages/curl:8.11.1', '-s', '-o', '/dev/null', '-w', '%{http_code}',
                *args, check=False)
    return int(output or 0)


def psql(project, statement):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=db')
    return sh('docker', 'exec', container, 'psql', '-U', 'crm', '-d', 'crm', '-A', '-t', '-c', statement)


def web_exec(project, *command):
    container = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}', '--filter',
                   'label=com.docker.compose.service=web')
    return sh('docker', 'exec', '-u', '0', container, *command)


def main(base):
    runtime.DOCKER_SOCKET = 'unix://' + phase3.docker_socket()
    phase3.trace_docker()
    phase3.sweep_previous_runs()
    run = Run(base)
    try:
        scenario(run, base)
    finally:
        run.close()


def scenario(run, base):
    step('Disposable infrastructure: backup server, S3-compatible secondary, controller and three servers')
    built = images(run)
    restic_binary(base)
    ensure('curlimages/curl:8.11.1')
    secondary = start_secondary(run, base)
    sh('docker', 'network', 'create', NETWORK)
    run.cleanup.append(lambda: sh('docker', 'network', 'rm', NETWORK, check=False))
    access = SimpleNamespace(identity=lambda value: value if value == OP else None, operators={OP})
    state = base / 'controller'
    state.mkdir()
    service = executor.build(state, access, None, state / 'backups', operations=False, local=False)
    nas = base / 'nas'
    for folder in ('config', 'data', 'trust'):
        (nas / folder).mkdir(parents=True)
    (nas / 'trust' / 'controller.pub').write_text(service.fleet.identity.sign_public)
    nas_name = f'vlyntro-nas-{SUFFIX}'
    sh('docker', 'run', '-d', '--name', nas_name, '--network', NETWORK, '-v', f'{nas / "config"}:/config', '-v', f'{nas / "data"}:/data',
       '-v', f'{nas / "trust"}:/trust:ro',
       '--read-only', '--tmpfs', '/tmp', '--cap-drop', 'ALL', '--cap-add', 'CHOWN', '--cap-add', 'DAC_OVERRIDE', '--cap-add', 'FOWNER',
       '--security-opt', 'no-new-privileges', f'vlyntro-backup-server:{SUFFIX}')
    run.cleanup.append(lambda: sh('docker', 'rm', '-f', '-v', nas_name, check=False))
    nas_ip = phase3.container_ip(nas_name)
    wait('backup server', lambda: curl_status(f'http://{nas_ip}:8000/') == 401, 60)
    socket_dir = base / 'run'
    socket_dir.mkdir()
    agent_socket = socket_dir / 'agent.sock'
    server = executor.serve(agent_socket, executor.AgentRequestHandler, service)
    stop = threading.Event()
    threads = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=service.work, args=(stop,), kwargs={'tick_every': 3}, daemon=True)]
    for thread in threads:
        thread.start()
    run.cleanup.append(lambda: (stop.set(), server.shutdown(), server.server_close()))
    request = lambda route, **fields: service.handle({'route': route, 'assertion': OP, **fields})
    hooks = ThreadingHTTPServer(('127.0.0.1', 0), Hooks)
    threading.Thread(target=hooks.serve_forever, daemon=True).start()
    run.cleanup.append(hooks.shutdown)

    request('backup-settings', servers_url=f'http://{nas_ip}:8000', maintenance_url=f'http://{nas_ip}:8001',
            registrar_url=f'http://{nas_ip}:8002', restic_image=built['restic'], network=NETWORK,
            webhook_url=f'http://127.0.0.1:{hooks.server_port}/hooks', secondary=secondary,
            secondary_access_key='synthetic-key', secondary_secret_key='synthetic-secret')
    assert backups.configured(service)
    print(f'   backup server {nas_ip}: append-only :8000, maintenance :8001, registrar :8002; secondary on moto S3')

    agents = {}

    def add_server(host, label):
        root = base / host
        (root / 'projects').mkdir(parents=True)
        request('register', host=host, label=label, environment='production', provider='Disposable', location='Test')
        code = request('enroll-code', server=host)
        policy = root / 'policy.json'
        policy.write_text(json.dumps({'server': host, 'operations': True, 'projects': {}, 'packages': {
            'root': str(root / 'projects'), 'registries': [f'{phase3.REGISTRY}/'], 'archive_image': built['busybox'],
            'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'teardown', 'transfer-out', 'transfer-in',
                        'dns-check', 'logs', 'resources', 'backup-offsite', 'restore-test', 'restore-offsite'], 'max_projects': 5},
            'backup': {'restic_image': built['restic'], 'endpoints': [f'http://{nas_ip}:8000'], 'network': NETWORK}}))
        policy.chmod(0o644)
        (root / 'work').mkdir()
        agent = agent_module.Agent(agent_module.State(root / 'state'), policy, agent_module.UnixTransport(str(agent_socket)),
                                   check_owner=False, work_dir=root / 'work')
        agent.enroll(host, code['code'], code['controller_fingerprint'])
        halt = threading.Event()
        threading.Thread(target=agent.run, args=(halt,), kwargs={'telemetry_every': 3, 'poll_every': 1}, daemon=True).start()
        run.cleanup.append(lambda: [instances.teardown_files(agent, agent.policy()['packages'], project, True, strict=False)
                                    for project in list(agent.packages.load())])
        run.cleanup.append(halt.set)
        agents[host] = SimpleNamespace(agent=agent, halt=halt, root=root)
        wait(f'{host} reporting', lambda: service.fleet.capabilities(host).get('backup'), 60)

    for host, label in (('alpha-vps', 'Alpha production'), ('beta-vps', 'Beta production'), ('alpha-spare', 'Alpha replacement')):
        add_server(host, label)
    print('   three servers enrolled; each agent policy pins the backup server')

    step('Provision two customer CRMs; Deploy protects each automatically')
    request('template-register', manifest=phase3.manifest_text(built))
    manifest = lifecycle.template(service, 'reference-crm')
    customers = {}

    def provision(company, host, project):
        customer = request('customer-create', company=company, email=f'owner@{project}.example')
        instance = package.check_instance(manifest, {'profile': 'production', 'project': project, 'activation': 'staged',
                                                     'branding': {'company': company}, 'modules': [], 'hostnames': {}})
        job, instance_id = secrets.token_hex(16), secrets.token_hex(8)
        login = {'email': f'owner@{project}.example', 'password': secrets.token_urlsafe(18), 'gate_user': 'owner'}
        sealed = lifecycle.seal_for(lifecycle.box_key(service, host), login, job, 'login')
        with service.store.connection(write=True) as db:
            db.execute("INSERT INTO instances VALUES (?,?,?,?,'production',?,?,'provisioning','{}',?,0,?,?,?,'')",
                       (instance_id, customer, host, project, manifest['name'], manifest['version'],
                        json.dumps({'branding': {'company': company}, 'modules': []}), int(time.time()), int(time.time()), job))
        service.store.enqueue(OP, host, project, 'provision', {'manifest': manifest, 'instance': instance, 'login': sealed,
                                                                 'gate': False, 'sample_data': False}, 'Provision', job)
        customers[project] = instance_id
        return instance_id

    provision('Alpha Glazing', 'alpha-vps', 'crm-alpha')
    provision('Beta Roofing', 'beta-vps', 'crm-beta')
    for host, project in (('alpha-vps', 'crm-alpha'), ('beta-vps', 'crm-beta')):
        wait(f'{project} protected and backed up', lambda: backups.recovery_points(service, host, project), 360, 2)
    repositories = {project: backups.repository_row(service, host, project)
                    for host, project in (('alpha-vps', 'crm-alpha'), ('beta-vps', 'crm-beta'))}
    assert repositories['crm-alpha']['user'] != repositories['crm-beta']['user']
    print('   each CRM has its own NAS account, repository and password; first scheduled recovery points taken')

    step('Customer data, a manual recovery point and an isolated restore test')
    psql('crm-alpha', "INSERT INTO customers (name, email) SELECT 'Synthetic ' || n, 'c' || n || '@alpha.example' "
                      "FROM generate_series(1, 25) AS n")
    web_exec('crm-alpha', 'sh', '-c', "printf 'signed contract (synthetic)' > /srv/documents/contract-001.txt")
    alpha_rows = int(psql('crm-alpha', 'SELECT count(*) FROM customers'))

    def queue(route, **fields):
        return wait(route, lambda: _try(route, **fields), 300, 2)

    def _try(route, **fields):
        try:
            return request(route, **fields) or True
        except ControlError as error:
            if any(word in str(error) for word in ('running', 'active', 'yet')):
                return None
            raise

    def job_row(job_id):
        with service.store.connection() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return dict(row) if row and row['status'] in ('succeeded', 'failed', 'needs review') else None

    def job_done(job_id, timeout=600):
        return wait(f'job {job_id[:8]}', lambda: job_row(job_id), timeout, 2)

    def instance_status(project):
        with service.store.connection() as db:
            return db.execute("SELECT status FROM instances WHERE server='alpha-vps' AND project=? "
                              "AND status NOT IN ('replaced', 'retired', 'deleted')", (project,)).fetchone()[0]

    manual = job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))
    assert manual['status'] == 'succeeded', manual
    points = backups.recovery_points(service, 'alpha-vps', 'crm-alpha')
    data_point = points[0]['snapshot']
    test = job_done(queue('backup-test', server='alpha-vps', project='crm-alpha', snapshot=data_point))
    assert test['status'] == 'succeeded', test
    with service.store.connection() as db:
        verdict = dict(db.execute('SELECT * FROM restore_tests WHERE job=?', (test['id'],)).fetchone())
    checks = json.loads(verdict['checks'])
    assert verdict['status'] == 'passed' and all(item['ok'] for item in checks), checks
    assert any(c['check'] == 'volume restored and verified' and c['detail'] == 'documents' for c in checks), checks
    print(f'   restore test passed in {verdict["seconds"]} s: ' + '; '.join(f'{c["check"]} ({c["detail"]})' for c in checks))

    step('A compromised customer server cannot reach other backups or delete its own')
    alpha = agents['alpha-vps'].agent
    probe_job = secrets.token_hex(16)
    sealed = backups.agent_credentials(service, repositories['crm-alpha'], 'alpha-vps', probe_job)
    stolen = instances.opened(alpha, sealed, {'job': probe_job, 'purpose': 'repository'})
    beta_user, alpha_user = repositories['crm-beta']['user'], repositories['crm-alpha']['user']
    other = {'repository': stolen['repository'].replace(f'/{alpha_user}/repo', f'/{beta_user}/repo'), 'password': stolen['password']}
    assert restic_as(other, ['snapshots']).returncode != 0, 'Alpha read Beta’s repository'
    forget = restic_as(stolen, ['forget', data_point])
    assert data_point in restic_as(stolen, ['snapshots', '--json'], check=True).stdout, 'Append-only allowed a forget'
    rest_user, rest_password = stolen['repository'].split('://', 1)[1].split('@', 1)[0].split(':', 1)
    snapshot_url = f'http://{nas_ip}:8000/{alpha_user}/repo/snapshots/{data_point}'
    assert curl_status('-u', f'{rest_user}:{rest_password}', '-X', 'DELETE', snapshot_url) == 403
    assert curl_status('-u', f'{rest_user}:{rest_password}', '-X', 'POST', '--data-binary', 'x', snapshot_url) == 403
    assert curl_status('-u', f'{rest_user}:{rest_password}', f'http://{nas_ip}:8001/{alpha_user}/repo/config') == 401
    forged = backup_registrar.sign_request(alpha.identity, 'ensure-user', {'user': beta_user, 'password': 'x' * 43})
    status = sh('curl', '-s', '--noproxy', '*', '-o', '/dev/null', '-w', '%{http_code}', '-H', 'Content-Type: application/json',
                '-d', json.dumps(forged), f'http://{nas_ip}:8002/v1/registrar', check=False)
    assert status == '403', status
    planted = restic_as(stolen, ['backup', '/etc/hostname', '--host', 'crm-alpha', '--json', '--quiet'], check=True)
    planted_id = json.loads(planted.stdout.strip().splitlines()[-1])['snapshot_id']
    print('   with Alpha’s own credentials: Beta’s repository 401; forget refused (' + forget.stderr.strip().splitlines()[-1][:60]
          + '); DELETE and overwrite 403; maintenance 401; forged registrar request 403')

    step('Recovery points before migrations and deployments')
    export = service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'job', {'name': 'export', 'scopes': ['configuration']}, 'Export')
    assert job_done(export)['status'] == 'succeeded'
    golive_job = secrets.token_hex(16)
    supplied = lifecycle.seal_for(lifecycle.box_key(service, 'alpha-vps'), {'OUTBOUND_TEST_URL': 'http://outbound.invalid/'},
                                  golive_job, 'supplied')
    service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {'supplied': supplied}, 'Go live', golive_job)
    assert job_done(golive_job)['status'] == 'succeeded'
    origins = [p['origin'] for p in backups.recovery_points(service, 'alpha-vps', 'crm-alpha')]
    assert 'pre-migration' in origins and 'pre-deploy' in origins, origins
    print('   export took a pre-migration point and go-live a pre-deploy point first:', ', '.join(origins))

    step('Restore in place from a chosen recovery point')
    psql('crm-alpha', "DELETE FROM customers WHERE name LIKE 'Synthetic %'")
    web_exec('crm-alpha', 'rm', '-f', '/srv/documents/contract-001.txt')
    restored = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                              confirmation='RESTORE crm-alpha@alpha-vps'))
    assert restored['status'] == 'succeeded', restored
    wait('application back', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert int(psql('crm-alpha', 'SELECT count(*) FROM customers')) == alpha_rows
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert 'pre-restore' in [p['origin'] for p in backups.recovery_points(service, 'alpha-vps', 'crm-alpha')]
    assert instance_status('crm-alpha') == 'staged', 'A restored production CRM comes back staged'
    env = json.loads(sh('docker', 'inspect', '--format', '{{json .Config.Env}}', sh('docker', 'ps', '-q', '--filter',
                     'label=com.docker.compose.project=crm-alpha', '--filter', 'label=com.docker.compose.service=web')))
    assert 'VLYNTRO_OUTBOUND=disabled' in env, 'Outbound delivery must be off after a restore'
    assert not sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=crm-alpha', '--filter',
                  'label=com.docker.compose.service=worker'), 'Singletons stay stopped until go-live'
    assert psql('crm-alpha', "SELECT count(*) FROM pg_database WHERE datname LIKE 'crm\\_pre\\_%'") == '1', 'The previous data is kept'
    print(f'   {alpha_rows} customer rows and the document are back, verified before the swap; a pre-restore point was taken '
          'first; the CRM is staged with outbound off and the previous database is kept')
    relive = secrets.token_hex(16)  # Going live again is the operator's separate, approved step.
    service.store.enqueue(OP, 'alpha-vps', 'crm-alpha', 'go-live', {}, 'Go live after the restore', relive)
    live = job_done(relive)
    assert live['status'] == 'succeeded' and instance_status('crm-alpha') == 'active', live

    # A swap that fails on real Docker and PostgreSQL must put back exactly what was there.
    psql('crm-alpha', "DELETE FROM customers WHERE id = (SELECT min(id) FROM customers)")
    # Not in the recovery point: a restore that was not rolled back would delete it (restic --delete).
    web_exec('crm-alpha', 'sh', '-c', 'echo amendment > /srv/documents/amendment-002.txt')
    rows_before = psql('crm-alpha', 'SELECT count(*) FROM customers')
    with patch.object(backup_agent, 'outbound_suppressed', return_value=False):
        failed = job_done(queue('backup-restore', server='alpha-vps', project='crm-alpha', snapshot=data_point,
                                confirmation='RESTORE crm-alpha@alpha-vps'))
    assert failed['status'] == 'failed' and 'rolled back' in failed['detail'], failed
    wait('application back after the rollback', lambda: psql('crm-alpha', 'SELECT 1') == '1', 120)
    assert psql('crm-alpha', 'SELECT count(*) FROM customers') == rows_before
    assert web_exec('crm-alpha', 'cat', '/srv/documents/amendment-002.txt') == 'amendment'
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert instance_status('crm-alpha') == 'active', 'A rolled-back restore keeps the instance live'
    assert not sh('docker', 'volume', 'ls', '-q', '--filter', 'name=-restore-'), 'No staged copies are left'
    print(f'   a restore failing after the swap rolled back on real Docker and PostgreSQL: {rows_before} rows and a document added '
          'after the recovery point are exactly as before, and the CRM stays live')

    step('Retention by explicit IDs, unexpected snapshots, secondary copy')
    request('backup-policy', server='alpha-vps', project='crm-alpha', keep_last=1, keep_daily=1, keep_weekly=0, keep_monthly=0,
            every_hours=24, verify_days=7)
    maintenance = service.store.enqueue('system:test', 'controller', 'backup:alpha-vps:crm-alpha', 'backup-maintenance',
                                        {'server': 'alpha-vps', 'project': 'crm-alpha'}, 'Retention')
    outcome = json.loads(job_done(maintenance)['result'] or '{}')
    assert outcome.get('forgotten', 0) >= 1 and outcome.get('unexpected') == 1, outcome
    listed = restic_as(stolen, ['snapshots', '--json'], check=True).stdout
    assert planted_id in listed, 'An unexpected snapshot must never be removed automatically'
    present = len(json.loads(listed))
    assert outcome.get('copied') == present, (outcome, present)  # Same set on the secondary, removals included.
    print(f'   kept {outcome["kept"]}, removed {outcome["forgotten"]}, 1 unexpected snapshot reported and kept; '
          f'{outcome["copied"]} recovery points on the S3 secondary')

    step('Failure notifications')
    backups.registrar(service, 'disable-user', user=alpha_user)
    failed = job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))
    assert failed['status'] == 'failed', failed
    wait('webhook', lambda: any(b'backup-failed' in body for _, body in Hooks.received), 60)
    header, body = next((h, b) for h, b in Hooks.received if b'backup-failed' in b)
    stamp, mac = (part.split('=', 1)[1] for part in header.split(','))
    secret = backups.notification_settings(service)['webhook_secret']
    assert hmac.compare_digest(mac, hmac.new(secret.encode(), f'{stamp}.'.encode() + body, hashlib.sha256).hexdigest())
    rotate = service.store.enqueue('system:test', 'controller', 'backup:alpha-vps:crm-alpha', 'backup-rotate',
                                   {'server': 'alpha-vps', 'project': 'crm-alpha'}, 'Rotate')
    assert job_done(rotate)['status'] == 'succeeded'
    assert job_done(queue('backup-now', server='alpha-vps', project='crm-alpha'))['status'] == 'succeeded'
    print('   a failed backup sent a signed critical webhook; rotating the NAS account restored backups')

    step('Controller self-backup and disaster recovery of the controller')
    controller_job = job_done(queue('controller-backup-now'))
    assert controller_job['status'] == 'succeeded', controller_job
    revealed = request('controller-backup-reveal')
    (base / 'dr').mkdir()
    (base / 'dr' / 'repository').write_text(revealed['repository'])
    (base / 'dr' / 'password').write_text(revealed['password'])
    recovered_state = base / 'recovered-controller'
    result = subprocess.run([sys.executable, str(ROOT / 'backups.py'), 'restore-controller', '--repository-file',
                             str(base / 'dr' / 'repository'), '--password-file', str(base / 'dr' / 'password'),
                             '--target', str(recovered_state)], capture_output=True, text=True, timeout=300,
                            env={**os.environ, 'PYTHONPATH': str(ROOT)})
    assert result.returncode == 0 and 'chain verified' in result.stdout, result.stdout + result.stderr
    restored_identity = protocol.Identity.load(json.loads((recovered_state / 'controller-identity.json').read_text()))
    assert restored_identity.sign_public == service.fleet.identity.sign_public
    print('   ' + result.stdout.strip())

    step('Lose Alpha’s server and recover the CRM onto a newly provisioned one')
    before = int(psql('crm-alpha', 'SELECT count(*) FROM customers'))
    late_job = secrets.token_hex(16)  # What the lost server would hold from its most recent job.
    late = instances.opened(alpha, backups.agent_credentials(service, backups.repository_row(service, 'alpha-vps', 'crm-alpha'),
                                                             'alpha-vps', late_job), {'job': late_job, 'purpose': 'repository'})
    assert restic_as(late, ['snapshots']).returncode == 0
    final_point = backups.recovery_points(service, 'alpha-vps', 'crm-alpha')[0]['snapshot']
    instances.teardown_files(alpha, alpha.policy()['packages'], 'crm-alpha', volumes=True)
    fenced_from = int(time.time())  # Alpha's agent stays online and polling throughout, like a compromised server.
    recovery = request('backup-recover', instance=customers['crm-alpha'], target='alpha-spare', snapshot=final_point,
                       confirmation='RECOVER crm-alpha@alpha-spare')
    finished = job_done(recovery['job'], 900)
    assert finished['status'] == 'succeeded', finished
    wait('repository follows the instance', lambda: (backups.repository_row(service, 'alpha-spare', 'crm-alpha') or {}).get('rotated'), 120, 2)
    assert int(psql('crm-alpha', 'SELECT count(*) FROM customers')) == before
    assert web_exec('crm-alpha', 'cat', '/srv/documents/contract-001.txt') == 'signed contract (synthetic)'
    assert restic_as(late, ['snapshots']).returncode != 0, 'Credentials captured on the lost server still work'
    after = job_done(queue('backup-now', server='alpha-spare', project='crm-alpha'))
    assert after['status'] == 'succeeded', after
    refused = job_done(backups.enqueue(service, 'alpha-vps', 'crm-alpha', 'backup-offsite', {'kind': 'manual'}, 'After recovery'))
    assert refused['status'] == 'failed', refused  # Refused by policy or by the fence; never dispatched either way.
    with service.store.connection() as db:
        assert backups.fenced(db, 'alpha-vps', 'crm-alpha') == 'alpha-spare', 'The old server stays fenced'
        sent = db.execute('SELECT count(*) FROM commands WHERE server=? AND project=? AND created >= ?',
                          ('alpha-vps', 'crm-alpha', fenced_from)).fetchone()[0]
    assert sent == 0, f'{sent} command(s) for crm-alpha reached the fenced server'
    agents['alpha-vps'].halt.set()
    print(f'   {before} customer rows and the document recovered on alpha-spare (staged, outbound off); the online old '
          'server was fenced first: no command reached it and its NAS password no longer works; backups continue from the new server')

    step('Storage monitoring and the audit trail')
    usage = backups.refresh_usage(service, force=True)
    sizes = usage['repositories']
    assert sizes.get(alpha_user, 0) > 0 and sizes.get(beta_user, 0) > 0
    overview = request('backups')
    assert overview['configured'] and len(overview['repositories']) == 2 and overview['controller']['latest']
    assert service.store.verify_journal()[1] is None
    print(f'   NAS {usage["free"] // 2 ** 30} GiB free; repositories: '
          + ', '.join(f'{user} {size // 1024} KiB' for user, size in sizes.items()) + '; journal chain verified')
    print('\nPhase 4 backup and disaster recovery acceptance passed.')


if __name__ == '__main__':
    phase3.disposable_host()
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory).resolve())
