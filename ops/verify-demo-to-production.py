"""Acceptance test: demo to production through the controller, with no manual server work.

An operator registers a template, creates a customer and a one-click demo,
records the sale (signed Vlyntro CRM events), registers a newly bought VPS,
lets Deploy bootstrap it over SSH, and promotes the demo into production.
Every step uses the same controller routes the dashboard calls. The "VPS" is
a disposable sshd container that only has the provider-installed bootstrap
key; it reaches the host's Docker daemon the way a real server uses its own.

Synthetic data only. Run on a disposable Docker host (CI or a scratch VM) through
ops/docker-netns.sh, which makes container addresses reachable under rootless Docker.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent as agent_module  # noqa: E402
import executor  # noqa: E402
import instances  # noqa: E402
import runtime  # noqa: E402

OP = 'operator@example.test'
REGISTRY = 'localhost:5000'
SUFFIX = secrets.token_hex(3)


def sh(*args, check=True, **options):
    result = subprocess.run(args, capture_output=True, text=True, timeout=900, **options)
    if check and result.returncode:
        raise AssertionError(f'{args[:4]} failed: {result.stderr[-600:]}')
    return result.stdout.strip()


def docker_socket():
    """The local daemon's Unix socket (rootless Docker puts it under XDG_RUNTIME_DIR)."""
    host = os.environ.get('DOCKER_HOST') or sh('docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
    if not host.startswith('unix://'):
        raise AssertionError(f'The acceptance tests need a local Docker daemon, not {host}')
    return host.removeprefix('unix://')


# Fixed names these acceptance tests create. A cancelled CI job is killed before its cleanup runs, and the worker's
# daemon outlives the job, so the next run first removes whatever an interrupted run left behind.
TEST_PROJECTS = ('demo-northwind-glass', 'crm-northwind-glass', 'vlyntro-caddy', 'crm-alpha', 'crm-beta', 'dev-alpha-copy',
                 'site-harbor', 'dev-northwind', 'dev-northwind-copy')
TEST_CONTAINERS = ('vlyntro-e2e-', 'vlyntro-nas-', 'vlyntro-restore-test-', 'vlyntro-restic-', 'vlyntro-test-registry')
TEST_NETWORKS = ('vlyntro-edge-', 'vlyntro-backup-')


def sweep_previous_runs():
    """Remove containers, volumes and networks an interrupted earlier run left. Only on a disposable host."""
    projects = [('--filter', f'label=com.docker.compose.project={project}') for project in TEST_PROJECTS]
    ids = {item for flags in projects for item in sh('docker', 'ps', '-aq', *flags).split()}
    ids |= {item for prefix in TEST_CONTAINERS for item in sh('docker', 'ps', '-aq', '--filter', f'name=^{prefix}').split()}
    if ids:
        sh('docker', 'rm', '-f', '-v', *sorted(ids), check=False)
    volumes = {item for flags in projects for item in sh('docker', 'volume', 'ls', '-q', *flags).split()}
    # Copies a restore keeps beside a test project (previous data, or staged data an uncertain swap left for review).
    volumes |= {item for project in TEST_PROJECTS
                for item in sh('docker', 'volume', 'ls', '-q', '--filter', f'label=vlyntro.restore-of={project}').split()}
    if volumes:
        sh('docker', 'volume', 'rm', '-f', *sorted(volumes), check=False)
    networks = {item for flags in projects for item in sh('docker', 'network', 'ls', '-q', *flags).split()}
    networks |= {item for name in TEST_NETWORKS for item in sh('docker', 'network', 'ls', '-q', '--filter', f'name={name}').split()}
    if networks:
        sh('docker', 'network', 'rm', *sorted(networks), check=False)
    if ids or volumes or networks:
        print(f'   removed what an interrupted run left: {len(ids)} containers, {len(volumes)} volumes, '
              f'{len(networks)} networks', flush=True)


def trace_docker():
    """Diagnostics only: report the Docker command behind an agent's 'Docker command failed' with the CLI's error.

    runtime.docker deliberately discards CLI errors. After a command has already failed, this runs it once more
    (never one that reads stdin) to capture stderr, prints both, and re-raises the original error unchanged.
    """
    original = runtime.docker

    def traced(*args, **options):
        try:
            return original(*args, **options)
        except runtime.ControlError:
            reason = '(reads stdin; not re-run)'
            if options.get('input') is None:
                env = {'PATH': runtime.SAFE_PATH, 'LC_ALL': 'C', 'HOME': os.environ.get('HOME', '/'),
                       **(options.get('extra_env') or {})}
                again = subprocess.run([runtime.DOCKER, '--host', runtime.DOCKER_SOCKET, *args], env=env,
                                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
                reason = again.stderr.strip()[-800:] or f'(exit {again.returncode} on re-run, no error text)'
            print(f'   docker command failed (may be expected): {" ".join(map(str, args))[:300]}\n     {reason}', flush=True)
            raise

    runtime.docker = traced


def disposable_host():
    """Refuse to run anywhere but a disposable Docker host."""
    hosted = os.getenv('GITHUB_ACTIONS') == 'true' and os.getenv('RUNNER_ENVIRONMENT') == 'github-hosted'
    if not hosted and os.getenv('VLYNTRO_DISPOSABLE_DOCKER') != '1':
        sys.exit('Run on a disposable Docker host: a GitHub-hosted runner, or set VLYNTRO_DISPOSABLE_DOCKER=1 '
                 '(the Mac Studio worker sets it).')


def digest(image):
    return sh('docker', 'image', 'inspect', '--format', '{{index .RepoDigests 0}}', image)


def wait(label, condition, timeout=300, every=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(every)
    raise AssertionError(f'Timed out waiting for {label}')


def step(text):
    print(f'\n== {text}', flush=True)


class Run:
    def __init__(self, base):
        self.base = base
        self.cleanup = []

    def close(self):
        for action in reversed(self.cleanup):
            try:
                action()
            except Exception as error:  # Best-effort teardown of disposable resources.
                print('cleanup:', type(error).__name__, error)


def ensure(image):
    if subprocess.run(['docker', 'image', 'inspect', image], capture_output=True).returncode:
        sh('docker', 'pull', '-q', image)


def prepare_images(run):
    step('Build the reference CRM in CI and publish it by digest')
    for image in ('postgres:17-alpine', 'busybox:1.37', 'caddy:2.10-alpine', 'ghcr.io/distribution/distribution:3.0.0'):
        ensure(image)
    base = os.environ.get('REFERENCE_BASE', 'postgres:17-alpine')
    if not sh('docker', 'ps', '-q', '--filter', 'name=^vlyntro-test-registry$'):
        sh('docker', 'rm', '-f', '-v', 'vlyntro-test-registry', check=False)
        sh('docker', 'run', '-d', '--name', 'vlyntro-test-registry', '-p', '127.0.0.1:5000:5000',
           'ghcr.io/distribution/distribution:3.0.0')
        run.cleanup.append(lambda: sh('docker', 'rm', '-f', '-v', 'vlyntro-test-registry', check=False))
    network = ['--network', os.environ['BUILD_NETWORK']] if os.environ.get('BUILD_NETWORK') else []
    sh('docker', 'build', '-q', *network, '--build-arg', f'BASE={base}', '-t', f'{REGISTRY}/reference-crm:ci', str(ROOT / 'ops/reference-crm'))
    # A cached build can finish before the freshly started registry listens: retry the push until it answers.
    wait('test registry', lambda: subprocess.run(['docker', 'push', '-q', f'{REGISTRY}/reference-crm:ci'],
                                                  capture_output=True, timeout=300).returncode == 0, 60, 2)
    vps_base = os.environ.get('VPS_BASE', base)
    sh('docker', 'build', '-q', *network, '--build-arg', f'BASE={vps_base}', '-t', 'vlyntro-test-vps', str(ROOT / 'ops/test-vps'))
    images = {'app': digest(f'{REGISTRY}/reference-crm:ci'), 'postgres': 'postgres:17-alpine@' + digest('postgres:17-alpine').split('@')[1],
              'busybox': digest('busybox:1.37'), 'caddy': 'caddy:2.10-alpine@' + digest('caddy:2.10-alpine').split('@')[1]}
    for name, value in images.items():
        print(f'   {name}: {value}')
    return images


def manifest_text(images):
    text = (ROOT / 'ops/reference-crm/vlyntro-package.template.json').read_text()
    return text.replace('IMAGE_DIGEST', images['app']).replace('POSTGRES_DIGEST', images['postgres'])


def caddy(run, name, sites):
    caddyfile = sites.parent / 'Caddyfile'
    caddyfile.write_text('{\n\tlocal_certs\n\tskip_install_trust\n}\nimport /etc/caddy/sites/*.caddy\n')
    sh('docker', 'run', '-d', '--name', name, '-v', f'{caddyfile}:/etc/caddy/Caddyfile:ro', '-v', f'{sites}:/etc/caddy/sites:ro',
       'caddy:2.10-alpine')
    run.cleanup.append(lambda: sh('docker', 'rm', '-f', '-v', name, check=False))


def https(address, host, path='/', user=None, data=None, cookie=None):
    args = ['curl', '-sk', '--noproxy', '*', '--max-time', '10', '--resolve', f'{host}:443:{address}', '-w', '\n%{http_code}']
    if user:
        args += ['-u', user]
    if cookie:
        args += ['-b', str(cookie), '-c', str(cookie)]
    if data:
        args += ['-d', data]
    output = sh(*args, f'https://{host}{path}', check=False)
    body, _, code = output.rpartition('\n')
    return int(code or 0), body


def container_ip(name):
    return sh('docker', 'inspect', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}', name).split()[0]


def main(base):
    runtime.DOCKER_SOCKET = 'unix://' + docker_socket()  # The in-process agents use the same daemon as the test.
    trace_docker()
    sweep_previous_runs()
    run = Run(base)
    try:
        scenario(run, base)
    finally:
        run.close()


def scenario(run, base):
    images = prepare_images(run)
    access = SimpleNamespace(identity=lambda value: value if value == OP else None, operators={OP})
    state = base / 'controller'
    state.mkdir()
    (state / 'crm-webhook-secret').write_text(secrets.token_hex(32))
    service = executor.build(state, access, None, state / 'backups', operations=False, local=False)
    socket_dir = base / 'sockets'
    socket_dir.mkdir(mode=0o755)
    socket_dir.chmod(0o755)  # mkdir's mode is masked by the umask (0077 on the Mac worker).
    agent_socket = socket_dir / 'agent.sock'
    server = executor.serve(agent_socket, executor.AgentRequestHandler, service)
    agent_socket.chmod(0o666)  # The containerised test VPS runs its agent as an unprivileged user.
    stop = threading.Event()
    threads = [threading.Thread(target=server.serve_forever, daemon=True),
               threading.Thread(target=service.work, args=(stop,), kwargs={'tick_every': 5}, daemon=True)]
    for thread in threads:
        thread.start()
    run.cleanup.append(lambda: (stop.set(), server.shutdown(), server.server_close()))
    request = lambda route, **fields: service.handle({'route': route, 'assertion': OP, **fields})

    step('Onboard the existing demo host (already running an agent)')
    host_root = base / 'demo-host'
    (host_root / 'sites').mkdir(parents=True)
    caddy(run, f'vlyntro-e2e-caddy-{SUFFIX}', host_root / 'sites')
    request('register', host='vlyntro-core-01', label='Vlyntro Core 01', environment='production', provider='SSD Nodes',
            location='Seattle', address='192.0.2.41')
    code = request('enroll-code', server='vlyntro-core-01')
    policy = host_root / 'agent-policy.json'
    policy.write_text(json.dumps({'server': 'vlyntro-core-01', 'operations': True, 'projects': {}, 'packages': {
        'root': str(host_root / 'projects'), 'registries': [f'{REGISTRY}/'], 'archive_image': images['busybox'],
        'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'teardown', 'transfer-out', 'transfer-in',
                    'dns-check', 'logs', 'resources'],
        'caddy': {'container': f'vlyntro-e2e-caddy-{SUFFIX}', 'sites': str(host_root / 'sites')}, 'max_projects': 10}}))
    policy.chmod(0o644)
    demo_agent = agent_module.Agent(agent_module.State(host_root / 'state'), policy, agent_module.UnixTransport(str(agent_socket)),
                                    check_owner=False)
    demo_agent.enroll('vlyntro-core-01', code['code'], code['controller_fingerprint'])
    threading.Thread(target=demo_agent.run, args=(stop,), kwargs={'telemetry_every': 4, 'poll_every': 1}, daemon=True).start()
    wait('demo host online', lambda: request('fleet')['servers'][0]['presence'] == 'online')
    run.cleanup.append(lambda: [instances.teardown_files(demo_agent, demo_agent.policy()['packages'], project, True)
                                for project in list(demo_agent.packages.load())])

    step('Register the CRM template and create a customer demo with one click')
    request('template-register', manifest=manifest_text(images))
    customer = request('customer-create', company='Northwind Glass', contact='Dana Reyes', email='dana@northwind.example',
                       crm_ref='crm-company-1042')
    request('lifecycle-setting', key='demo_domain', value='demo.vlyntro.test')
    demo = request('demo-create', customer=customer, template='reference-crm', **{'branding.color': '#2A6F4E', 'module.pipeline': 'on'})
    print('   requested', demo['project'], 'on', demo['server'], '->', demo['hostnames'])
    wait('demo active', lambda: request('customers')['customers'][0]['instances'][0]['status'] in ('active', 'failed'), 240)
    instance = request('customers')['customers'][0]['instances'][0]
    assert instance['status'] == 'active', instance
    login = request('reveal', instance=demo['instance'])
    caddy_a = container_ip(f'vlyntro-e2e-caddy-{SUFFIX}')
    host = demo['hostnames']['app']
    assert https(caddy_a, host)[0] == 401, 'Demo must sit behind the access gate'
    gate = f'{login["gate_user"]}:{login["password"]}'
    cookie = base / 'demo.cookie'
    https(caddy_a, host, '/login', gate, f'email={login["email"]}&password={login["password"]}', cookie)
    status, page = https(caddy_a, host, '/', gate, cookie=cookie)
    assert status == 200 and 'Northwind Glass' in page and '<b id="customers">5</b>' in page, page
    print('   gate 401 for anonymous; operator-revealed login signs in; 5 synthetic customers; outbound disabled')
    demo_status = lambda: request('customers')['customers'][0]['instances'][0]['status']
    wait('demo reported by its agent', lambda: demo['project'] in service.fleet.policy('vlyntro-core-01'), 60)
    request('demo-suspend', instance=demo['instance'])
    wait('demo paused', lambda: demo_status() == 'suspended', 120)
    assert https(caddy_a, host)[0] == 503, 'A paused demo shows the paused notice'
    request('demo-resume', instance=demo['instance'])
    wait('demo resumed', lambda: demo_status() == 'active', 180)
    assert https(caddy_a, host)[0] == 401, 'Resuming must restore the access gate'
    assert https(caddy_a, host, '/', gate, cookie=cookie)[0] == 200, 'The same login still opens the resumed demo'
    print('   paused shows a notice; resumed keeps the access gate and the same login')
    web = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={demo["project"]}',
             '--filter', 'label=com.docker.compose.service=web')
    egress = subprocess.run(['docker', 'exec', web, 'python3', '-c', "import urllib.request;urllib.request.urlopen('http://1.1.1.1',timeout=4)"],
                            capture_output=True)
    assert egress.returncode != 0, 'Demo containers must not reach the internet'
    print('   demo has no network egress')
    db = sh('docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={demo["project"]}',
            '--filter', 'label=com.docker.compose.service=db')
    sh('docker', 'exec', db, 'psql', '-U', 'crm', '-d', 'crm', '-c',
       "INSERT INTO customers (name, email) VALUES ('Northwind HQ', 'ops@northwind.example'), ('Northwind Annex', 'annex@northwind.example');"
       "INSERT INTO deals (customer, title, value) VALUES ('Northwind HQ', 'Lobby curtain wall', 96000);")
    print('   the prospect entered 2 real customers and 1 deal during the trial')

    step('Close the sale: signed events from Vlyntro CRM')
    secret = (state / 'crm-webhook-secret').read_text()
    for kind in ('proposal.sent', 'proposal.accepted', 'invoice.paid'):
        body = json.dumps({'id': 'evt_' + secrets.token_hex(8), 'type': kind, 'customer': {'ref': 'crm-company-1042'}}).encode()
        stamp = str(int(time.time()))
        signature = hmac.new(secret.encode(), stamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
        result = service.agent_request({'type': 'external:crm-event', 'raw': base64.b64encode(body).decode(),
                                        'signature': f't={stamp},v1={signature}'})
        print(f'   {kind}: {result["status"]}')
    forged = service.agent_request
    try:
        forged({'type': 'external:crm-event', 'raw': base64.b64encode(b'{"id":"evt_forged00","type":"invoice.paid"}').decode(),
                'signature': f't={int(time.time())},v1={"0" * 64}'})
        raise AssertionError('A forged event was accepted')
    except executor.ControlError:
        print('   forged event rejected')
    assert request('customer', customer=customer)['customer']['stage'] == 'paid'

    step('Register the newly purchased VPS and let Deploy bootstrap it over SSH')
    vps_root = base / 'vps-root'  # Bind-mounted at the same path so the host daemon and the VPS agree.
    vps_root.mkdir(mode=0o755)
    vps_root.chmod(0o755)  # mkdir's mode is masked by the umask (0077 on the Mac worker).
    run.cleanup.append(lambda: shutil.rmtree(vps_root, ignore_errors=True))
    vps = f'vlyntro-e2e-vps-{SUFFIX}'
    request('register', host='northwind-vps', label='Northwind production', environment='production', provider='SSD Nodes',
            location='Seattle', purpose='Dedicated Northwind Glass CRM')
    started = request('onboard-begin', server='northwind-vps')
    print('   bootstrap key to paste at purchase:', started['public_key'][:44] + '…')
    sh('docker', 'run', '-d', '--name', vps, '-v', f'{docker_socket()}:/var/run/docker.sock', '-v', f'{vps_root}:{vps_root}',
       '-v', f'{socket_dir}:/run/vlyntro', 'vlyntro-test-vps')
    run.cleanup.append(lambda: sh('docker', 'rm', '-f', '-v', vps, check=False))

    # Registered before the bootstrap, so a failed run leaves no proxy or production project behind.
    def remove_production():
        sh('docker', 'compose', '-p', 'crm-northwind-glass', 'down', '-v', '-t', '0', check=False)
        sh('docker', 'compose', '-p', 'vlyntro-caddy', 'down', '-v', '-t', '0', check=False)
        sh('docker', 'network', 'rm', 'vlyntro-edge-crm-northwind-glass', check=False)
    run.cleanup.append(remove_production)
    # What the provider does at purchase: install the operator's chosen SSH key for root.
    sh('docker', 'exec', vps, 'sh', '-c', f'printf "%s\\n" "{started["public_key"]}" > /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys'
       ' && (getent group docker || groupadd -o -g "$(stat -c %g /var/run/docker.sock)" docker)'
       # As Ubuntu cloud images do: a provider drop-in enabling passwords, which a later-sorting file cannot override.
       ' && printf "PasswordAuthentication yes\\n" > /etc/ssh/sshd_config.d/50-cloud-init.conf')
    address = container_ip(vps)
    request('server-update', host='northwind-vps', address=address)  # Typed in from the provider's email.
    request('onboard-settings', root=str(vps_root), archive_image=images['busybox'], caddy_image=images['caddy'],
            registries=f'{REGISTRY}/', controller_url='unix:/run/vlyntro/agent.sock', tls='internal',
            steps='accounts proxy agent ssh', publish='none')  # Reached over the Docker network, like the demo host.
    wait('sshd', lambda: subprocess.run(['ssh-keyscan', '-T', '2', address], capture_output=True, text=True).stdout.strip(), 30)
    scanned = request('onboard-scan', server='northwind-vps')
    console = sh('docker', 'exec', vps, 'ssh-keygen', '-lf', '/etc/ssh/ssh_host_ed25519_key.pub').split()[1]
    assert console in scanned['fingerprints'], 'The scanned key must match what the provider console shows'
    request('onboard-trust', server='northwind-vps', fingerprint=console)
    draft = request('review', server='controller', project='northwind-vps', action='bootstrap')
    request('confirm', id=draft['id'], confirmation=draft['phrase'])
    print('   host key pinned:', console, '| approved with', repr(draft['phrase']))
    wait('bootstrap', lambda: request('job', id=draft['id'])['status'] in ('succeeded', 'failed', 'needs review'), 300)
    result = request('job', id=draft['id'])
    assert result['status'] == 'succeeded', result
    print('  ', result['detail'])
    keys = sh('docker', 'exec', vps, 'cat', '/root/.ssh/authorized_keys', check=False)
    assert 'vlyntro-deploy-bootstrap' not in keys, 'The bootstrap key must be removed from the server'
    assert request('onboarding')['onboarding'][0]['status'] == 'bootstrapped'
    policy_mode = sh('docker', 'exec', vps, 'stat', '-c', '%U %a', '/etc/vlyntro/agent-policy.json')
    assert policy_mode == 'root 644', policy_mode
    applied = sh('docker', 'exec', vps, 'sshd', '-T', '-C', 'user=root,host=check,addr=192.0.2.10')
    assert 'passwordauthentication no' in applied.splitlines(), 'Password logins must be off as sshd applies its settings'
    assert 'SSH hardening verified' in result['detail'], result['detail']
    print('   bootstrap key removed from the VPS and erased from the controller; password logins off as sshd applies them, '
          'despite the provider\'s 50-cloud-init drop-in; agent policy root-owned')
    sh('docker', 'exec', '-d', '-u', 'vlyntro-agent', vps, 'sh', '-c',
       'cd /var/lib/vlyntro-agent && exec python3 /opt/vlyntro/agent/agent.py run --state /var/lib/vlyntro-agent '
       '--policy /etc/vlyntro/agent-policy.json --controller unix:/run/vlyntro/agent.sock > /var/lib/vlyntro-agent/agent.log 2>&1')
    wait('VPS online', lambda: any(row['host'] == 'northwind-vps' and row['presence'] == 'online' for row in request('fleet')['servers']), 120)
    print('   VPS agent enrolled and reporting')

    step('Promote to production: selective data, verification, domain, go-live')
    plan = request('promotion-start', instance=demo['instance'], server='northwind-vps', mode='selective',
                   owner_email='dana@northwind.example')
    request('promotion-select', plan=plan, **{'scope.configuration': 'on', 'scope.customer': 'on'})
    try:
        request('promotion-select', plan=plan, confirm='on', **{'scope.configuration': 'on', 'scope.customer': 'on'})
        raise AssertionError('A selection must not be approved before its count finishes')
    except executor.ControlError as error:
        assert 'Count what would move' in str(error), error
    view = wait('selection preview', lambda: (lambda p: p if p['stages'][1]['status'] == 'waiting' else None)(request('promotion', plan=plan)), 120)
    print('   preview counts:', view['stages'][1]['evidence']['counts'])
    request('promotion-select', plan=plan, confirm='on', **{'scope.configuration': 'on', 'scope.customer': 'on'})

    def at(stage_key):
        current = request('promotion', plan=plan)
        failed = [item for item in current['stages'] if item['status'] == 'failed']
        if failed:
            raise AssertionError(f'Stage failed: {failed[0]}')
        return current if current['current'] == stage_key else None

    try:
        view = wait('automated stages', lambda: at('domain'), 600)
    except AssertionError:
        for item in request('promotion', plan=plan)['stages']:
            print('   stalled plan:', item['key'], item['status'], item.get('detail', ''))
        raise
    for item in view['stages'][2:8]:
        print(f'   {item["label"]}: {item["status"]} {item.get("detail", "")}')
    request('promotion-domain', plan=plan, **{'host.app': 'crm.northwind.test'},
            dns_override='Disposable test network: no public DNS exists for crm.northwind.test')
    view = wait('domain routed', lambda: at('go-live'), 180)
    print('  ', view['stages'][8]['detail'])
    request('promotion-approve', plan=plan, confirmation='GO LIVE crm-northwind-glass@northwind-vps',
            **{'supply.OUTBOUND_TEST_URL': 'http://192.0.2.10/'})
    wait('go-live', lambda: at('retire-demo'), 180)
    request('promotion-approve', plan=plan, confirmation='RETIRE demo-northwind-glass')
    wait('completed', lambda: request('promotion', plan=plan)['status'] == 'completed', 180)
    final = request('promotion', plan=plan)
    for item in final['stages'][8:]:
        print(f'   {item["label"]}: {item["status"]} {item.get("detail", "")}')

    step('Verify production from the outside and inside')
    production = next(row for row in request('customer', customer=customer)['customer']['instances'] if row['kind'] == 'production')
    owner = request('reveal', instance=production['id'])
    caddy_b = container_ip('vlyntro-caddy')
    cookie = base / 'production.cookie'
    https(caddy_b, 'crm.northwind.test', '/login', data=f'email={owner["email"]}&password={owner["password"]}', cookie=cookie)
    status, page = https(caddy_b, 'crm.northwind.test', '/', cookie=cookie)
    assert status == 200 and '<b id="customers">2</b>' in page and 'Outbound: live' in page, page
    pdb = sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=crm-northwind-glass',
             '--filter', 'label=com.docker.compose.service=db')
    psql = lambda query: sh('docker', 'exec', pdb, 'psql', '-U', 'crm', '-d', 'crm', '-At', '-c', query)
    assert psql('SELECT count(*) FROM customers WHERE seed_batch IS NOT NULL') == '0'
    assert psql("SELECT count(*) FROM users WHERE email LIKE 'demo@%'") == '0'
    wait('worker active', lambda: psql("SELECT count(*) FROM outbound_log WHERE result NOT LIKE 'suppressed%'") != '0', 60)
    print('   customer owner signs in over HTTPS; 2 customer records, 0 synthetic, no demo login; worker live')
    retired, _ = https(caddy_a, host, '/', gate)
    assert retired == 503, retired
    record = request('customer', customer=customer)
    assert record['customer']['stage'] == 'live'
    assert service.store.verify_journal()[1] is None
    print(f'   demo shows a paused notice (503); customer is live; journal chain verified ({service.store.verify_journal()[0]} entries)')
    print('\nDemo-to-Production acceptance passed: no manual server edits or SSH commands.')


if __name__ == '__main__':
    disposable_host()
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory).resolve())
