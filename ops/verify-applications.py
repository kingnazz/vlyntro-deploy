#!/usr/bin/env python3
"""Phase 5 acceptance: deploying and managing applications on disposable infrastructure.

One controller, one server with a real agent, the managed Caddy proxy (local CA) and digest-pinned images in a
throwaway registry. GitHub and Cloudflare are in-process stand-ins shaped like their documented API responses, and
hostnames resolve only through the records Deploy created in that stand-in zone. Nothing outside this run is touched.

Proves, through the controller's own routes:
  * a website package read from a GitHub repository at a commit, deployed with one request: DNS record created,
    HTTPS served with a certificate the server checks, health path answered, limits sized, production staged;
  * write-only secrets reaching the application; go-live; update and rollback by digest;
  * a CRM development environment with manual DNS: the pipeline waits for the record, then completes behind
    the access gate;
  * archive (paused notice, data kept) and unarchive.
Development copies are proven in ops/verify-backups.py, which has the backup server they restore from.
"""
import base64
import importlib.util
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('phase3', ROOT / 'ops' / 'verify-demo-to-production.py')
phase3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase3)
sh, wait, step, ensure, digest, Run, https = phase3.sh, phase3.wait, phase3.step, phase3.ensure, phase3.digest, phase3.Run, phase3.https

import agent as agent_module  # noqa: E402
import executor  # noqa: E402
import instances  # noqa: E402
import runtime  # noqa: E402
from test_repositories import APP_ROOT, SOURCE, STATIC_ROOT, GitHubRelease  # noqa: E402

OP = phase3.OP
SUFFIX = phase3.SUFFIX
REGISTRY = phase3.REGISTRY
ZONE, ZONE_ID = 'apps.test', 'a' * 32
CF_TOKEN = 'cf-acceptance-' + 'k' * 24
COMMITS = {'1.0.0': '1' * 40, '1.1.0': '2' * 40}


class Services:
    """GitHub (contents and commits) and Cloudflare (zones and DNS records), in one transport."""

    def __init__(self):
        self.manifests, self.branch, self.records = {}, '1.0.0', []
        self.methods = []
        self.lock = threading.Lock()

    def __call__(self, method, url, token, body=None):
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        with self.lock:
            self.methods.append((parts.netloc, method))
            if parts.netloc == 'api.github.com':
                if parts.path == '/repos/kingnazz/reference-site/commits/main':
                    return 200, {'sha': COMMITS[self.branch]}
                if parts.path == '/repos/kingnazz/reference-site/contents/vlyntro-package.json':
                    version = next((key for key, sha in COMMITS.items() if sha == query.get('ref')), None)
                    if version is None:
                        return 404, {'message': 'No commit found for the ref'}
                    raw = json.dumps(self.manifests[version]).encode()
                    return 200, {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(raw).decode()}
                return 404, {'message': 'Not Found'}
            if parts.netloc == 'api.cloudflare.com':
                if token != CF_TOKEN:
                    return 403, {'success': False, 'errors': [{'code': 9109, 'message': 'Invalid access token'}]}
                if parts.path == '/client/v4/zones':
                    return 200, {'success': True, 'result': [{'id': ZONE_ID, 'name': ZONE, 'status': 'active'}] if query.get('name') == ZONE else []}
                if parts.path == f'/client/v4/zones/{ZONE_ID}/dns_records':
                    if method == 'GET':
                        return 200, {'success': True, 'result': [item for item in self.records if item['name'] == query.get('name.exact')
                                                                 and (not query.get('type') or item['type'] == query['type'])]}
                    if method == 'POST':
                        record = {**body, 'id': secrets.token_hex(16)}
                        self.records.append(record)
                        return 200, {'success': True, 'result': record}
            return 404, {}

    def resolve(self, host):
        return [item['content'] for item in self.records if item['name'] == host and item['type'] == 'A']


def site_images():
    step('Build the reference website twice (1.0.0 and 1.1.0) and publish both by digest')
    ensure('busybox:1.37')
    built = {}
    for version in COMMITS:
        tag = f'{REGISTRY}/reference-site:{version}'
        network = ['--network', os.environ['BUILD_NETWORK']] if os.environ.get('BUILD_NETWORK') else []
        sh('docker', 'build', '-q', *network, '--build-arg', f'SITE_VERSION={version}', '-t', tag, str(ROOT / 'ops/reference-site'))
        sh('docker', 'push', '-q', tag)
        built[version] = digest(tag)
        print(f'   {version}: {built[version]}')
    return built


def site_manifest(version, image):
    text = (ROOT / 'ops/reference-site/vlyntro-package.template.json').read_text()
    return json.loads(text.replace('SITE_VERSION', version).replace('SOURCE_REVISION', COMMITS[version]).replace('IMAGE_DIGEST', image))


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
    images = phase3.prepare_images(run)
    site = site_images()
    services = Services()
    for version, image in site.items():
        services.manifests[version] = site_manifest(version, image)

    step('Controller, a server with its agent and the managed proxy')
    access = SimpleNamespace(identity=lambda value: value if value == OP else None, operators={OP})
    state = base / 'controller'
    state.mkdir()
    service = executor.build(state, access, None, state / 'backups', operations=False, local=False)
    service.service_transport = lambda name: services
    socket_dir = base / 'sockets'
    socket_dir.mkdir(mode=0o755)
    socket_dir.chmod(0o755)
    agent_socket = socket_dir / 'agent.sock'
    server = executor.serve(agent_socket, executor.AgentRequestHandler, service)
    stop = threading.Event()
    for target, kwargs in ((server.serve_forever, {}), (service.work, {'tick_every': 3})):
        threading.Thread(target=target, args=(stop,) if kwargs else (), kwargs=kwargs, daemon=True).start()
    run.cleanup.append(lambda: (stop.set(), server.shutdown(), server.server_close()))
    request = lambda route, **fields: service.handle({'route': route, 'assertion': OP, **fields})

    host_root = base / 'apps-01'
    (host_root / 'sites').mkdir(parents=True)
    proxy = f'vlyntro-e2e-apps-caddy-{SUFFIX}'
    phase3.caddy(run, proxy, host_root / 'sites')
    proxy_ip = phase3.container_ip(proxy)
    request('register', host='apps-01', label='Apps 01', environment='staging', provider='Disposable', location='Test', address=proxy_ip)
    code = request('enroll-code', server='apps-01')
    policy = host_root / 'agent-policy.json'
    policy.write_text(json.dumps({'server': 'apps-01', 'operations': True, 'projects': {}, 'packages': {
        'root': str(host_root / 'projects'), 'registries': [f'{REGISTRY}/'], 'archive_image': images['busybox'],
        'prefixes': ['demo-', 'crm-', 'dev-', 'site-', 'app-'],
        'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'teardown', 'dns-check', 'logs', 'resources',
                    'configure', 'upgrade', 'health-check'],
        'caddy': {'container': proxy, 'sites': str(host_root / 'sites')}, 'health_address': proxy_ip, 'max_projects': 10,
        'repository_stage': True}}))
    policy.chmod(0o644)
    agent = agent_module.Agent(agent_module.State(host_root / 'state'), policy, agent_module.UnixTransport(str(agent_socket)),
                               check_owner=False)
    agent.enroll('apps-01', code['code'], code['controller_fingerprint'])
    threading.Thread(target=agent.run, args=(stop,), kwargs={'telemetry_every': 3, 'poll_every': 1}, daemon=True).start()
    wait('server online', lambda: request('fleet')['servers'][0]['presence'] == 'online')
    run.cleanup.append(lambda: [instances.teardown_files(agent, agent.policy()['packages'], project, True, strict=False)
                                for project in list(agent.packages.load())])
    original = socket.getaddrinfo

    def resolver(host, *args, **kwargs):
        """The world's DNS, for these test zones: only what Deploy (or the operator) published."""
        if isinstance(host, str) and host.endswith('.test'):
            found = services.resolve(host)
            if not found:
                raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, args[0] if args else 443)) for address in found]
        return original(host, *args, **kwargs)
    patcher = patch('socket.getaddrinfo', resolver)
    patcher.start()
    run.cleanup.append(patcher.stop)
    print(f'   apps-01 online; proxy {proxy_ip} with a local CA; every package action allowed by its root-owned policy')

    step('Connect a GitHub repository and a Cloudflare zone')
    source = request('source-connect', owner='kingnazz', repo='reference-site')
    assert (source['name'], source['version']) == ('reference-site', '1.0.0'), source
    request('zone-connect', zone=ZONE, token=CF_TOKEN)
    request('template-register', manifest=phase3.manifest_text(images))
    customer = request('customer-create', company='Harbor Point Dental')
    print('   reference-site 1.0.0 registered from kingnazz/reference-site at', COMMITS['1.0.0'][:12], f'; zone {ZONE} connected')

    def app(instance):
        return request('app', instance=instance)

    def deployed(instance, timeout=420):
        def finished():
            view = app(instance)
            first = next(item for item in view['deployments'] if item['kind'] == 'deploy')
            return view if first['status'] in ('succeeded', 'failed') else None
        view = wait('deployment', finished, timeout, 2)
        first = next(item for item in view['deployments'] if item['kind'] == 'deploy')
        assert first['status'] == 'succeeded', first
        return view, {step['key']: step for step in first['steps']}

    def latest(instance, kind, timeout=300):
        def done():
            item = next((entry for entry in app(instance)['deployments'] if entry['kind'] == kind), None)
            return item if item and item['status'] != 'running' else None
        item = wait(kind, done, timeout, 2)
        assert item['status'] == 'succeeded', item
        return item

    step('One request deploys the website: DNS, HTTPS, health, limits')
    made = request('app-deploy', template='reference-site', slug='harbor', customer=customer, environment='production',
                   server='apps-01', domain=f'harbor.{ZONE}', size='small', backups='daily', login_email='office@harbor.test')
    assert made['project'] == 'site-harbor', made
    view, steps = deployed(made['instance'])
    assert services.records == [{'type': 'A', 'name': f'harbor.{ZONE}', 'content': proxy_ip, 'ttl': 1, 'proxied': False,
                                 'comment': 'Managed by Vlyntro Deploy', 'id': services.records[0]['id']}], services.records
    assert 'healthy' in steps['https']['detail'], steps['https']
    assert steps['backups']['status'] == 'skipped', steps['backups']
    assert view['app']['status'] == 'staged', view['app']
    status, page = https(proxy_ip, f'harbor.{ZONE}')
    assert status == 200 and 'Version 1.0.0' in page, (status, page)
    overrides = (host_root / 'projects' / 'site-harbor' / 'compose.resources.yaml').read_text()
    assert 'mem_limit: "64m"' in overrides, overrides
    assert not any(method in ('PUT', 'PATCH', 'DELETE') for host, method in services.methods if host == 'api.cloudflare.com')
    print(f'   A record harbor.{ZONE} → {proxy_ip} created; {steps["https"]["detail"]}; small size gives 64m; staged; '
          f'backups: {steps["backups"]["detail"]}')

    step('Write-only secrets, then go live')
    request('app-secrets', instance=made['instance'], **{'secret.SITE_NOTICE': 'Closed on Friday for training'})
    latest(made['instance'], 'configure')
    def running_env():
        web = sh('docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=site-harbor', '--filter',
                 'label=com.docker.compose.service=web')
        return json.loads(sh('docker', 'inspect', '--format', '{{json .Config.Env}}', web))
    assert "SITE_NOTICE='Closed on Friday for training'" in (host_root / 'projects' / 'site-harbor' / 'app.env').read_text()
    assert 'SITE_NOTICE=Closed on Friday for training' in running_env(), 'the running container has the value'
    with service.store.connection() as db:
        everything = json.dumps([[dict(row) for row in db.execute(f'SELECT * FROM {table}')] for table in ('jobs', 'journal', 'deployments', 'instances')])
    assert 'Closed on Friday' not in everything, 'secret values never reach the controller in plain text'
    assert [item['set'] for item in app(made['instance'])['secrets']] == [True]
    request('app-go-live', instance=made['instance'], confirmation='GO LIVE site-harbor')
    wait('live', lambda: app(made['instance'])['app']['status'] == 'active', 120, 2)
    print('   the value reached the application’s environment on the server and nowhere else; went live with a typed phrase')

    step('Update to 1.1.0 from GitHub, then roll back')
    services.branch = '1.1.0'
    assert request('source-refresh', source=source['source'])['new'] is True
    request('app-update', instance=made['instance'], version='1.1.0')
    latest(made['instance'], 'update')
    assert 'Version 1.1.0' in https(proxy_ip, f'harbor.{ZONE}')[1]
    assert app(made['instance'])['app']['version'] == '1.1.0'
    request('app-rollback', instance=made['instance'], confirmation='ROLL BACK site-harbor')
    latest(made['instance'], 'rollback')
    assert 'Version 1.0.0' in https(proxy_ip, f'harbor.{ZONE}')[1]
    assert app(made['instance'])['app']['version'] == '1.0.0'
    assert 'SITE_NOTICE=Closed on Friday for training' in running_env(), 'secrets survive updates and rollbacks'
    request('app-health', instance=made['instance'])
    latest(made['instance'], 'health')
    print('   1.1.0 served after the update and 1.0.0 after the rollback, same secrets; an on-demand health check passed')

    step('A CRM development environment with manual DNS')
    crm = request('app-deploy', template='reference-crm', slug='northwind', customer=customer, environment='development',
                  server='apps-01', domain='crm.northwind.test', backups='off', login_email='dev@northwind.test')
    assert crm['project'] == 'dev-northwind', crm

    def waiting_for_record():
        steps = {step['key']: step for step in next(item for item in app(crm['instance'])['deployments'] if item['kind'] == 'deploy')['steps']}
        return steps['dns'] if 'Create this record' in steps['dns'].get('detail', '') else None
    dns = wait('the record to add', waiting_for_record, 420, 2)
    assert f'crm.northwind.test A {proxy_ip}' in dns['detail'], dns
    services.records.append({'type': 'A', 'name': 'crm.northwind.test', 'content': proxy_ip})  # The operator adds it.
    view, steps = deployed(crm['instance'])
    assert view['app']['status'] == 'active' and view['app']['kind'] == 'development', view['app']
    assert https(proxy_ip, 'crm.northwind.test')[0] == 401, 'a development environment sits behind the access gate'
    print(f'   waited on “{dns["detail"]}”, then DNS, HTTPS and health passed; the access gate answers 401')

    step('Archive and unarchive')
    request('app-archive', instance=crm['instance'], confirmation='ARCHIVE dev-northwind')
    latest(crm['instance'], 'archive')
    assert app(crm['instance'])['app']['status'] == 'archived'
    assert https(proxy_ip, 'crm.northwind.test')[0] == 503, 'an archived application shows the paused notice'
    assert sh('docker', 'volume', 'ls', '-q', '--filter', 'label=com.docker.compose.project=dev-northwind'), 'its data is kept'
    request('app-unarchive', instance=crm['instance'])
    latest(crm['instance'], 'unarchive')
    assert app(crm['instance'])['app']['status'] == 'active'
    assert https(proxy_ip, 'crm.northwind.test')[0] == 401
    print('   archived: paused notice, volumes kept; unarchived behind the same gate')
    print('\nPhase 5 application acceptance passed.')

    step('Deploy a verified AMD64 Next.js release through the signed staging path')
    tag = f'{REGISTRY}/reference-nextjs:acceptance-{SUFFIX}'
    network = ['--network', os.environ['BUILD_NETWORK']] if os.environ.get('BUILD_NETWORK') else []
    sh('docker', 'build', '-q', '--platform', 'linux/amd64', *network, '-t', tag, str(ROOT / APP_ROOT))
    assert sh('docker', 'image', 'inspect', '--format', '{{.Os}}/{{.Architecture}}', tag) == 'linux/amd64'
    sh('docker', 'push', '-q', tag)
    release = GitHubRelease(digest(tag))
    service.service_transport = lambda name: release.transport if name == 'GitHub' else services
    service.artifact_download = release.download
    with patch.dict(os.environ, {'VLYNTRO_APPLICATION_NAMESPACE': ZONE,
                                 'VLYNTRO_REPOSITORY_POLICY': json.dumps({SOURCE: release.trust})}):
        review = request('repository-review', owner='kingnazz', repo='vlyntro-deploy', branch='main', root=APP_ROOT)
        preview = request('repository-deploy', review=review['review'], server='apps-01', slug='reference')
        view, steps = deployed(preview['instance'])
    staged_host = view['app']['hostnames']['app']
    assert view['domains'] == [{'host': staged_host, 'kind': 'Automatic staging', 'dns': 'Verified',
                                'ssl': 'Internal certificate', 'ready': True}], view['domains']
    assert steps['https']['checks'][staged_host]['verified']
    assert https(proxy_ip, staged_host, '/health')[0] == 401
    login = request('reveal', instance=preview['instance'])
    code, body = https(proxy_ip, staged_host, '/health', user=f'{login["gate_user"]}:{login["password"]}')
    assert code == 200 and json.loads(body) == {'status': 'ok'}
    assert instances.internal(instances.EDGE_PREFIX + preview['project'])
    assert instances.internal(instances.EDGE_PREFIX + crm['project'])
    for project in (crm['project'], preview['project']):
        members = json.loads(sh('docker', 'network', 'inspect', '--format', '{{json .Containers}}',
                                instances.EDGE_PREFIX + project))
        assert len(members) == 2 and {item['Name'] for item in members.values()} == {proxy, f'{project}-web-1'}, members
    print('   The staged image is AMD64, HTTPS requires a gate, its credentials stop at Caddy, and the projects have separate internal edge networks.')

    def running_image(project):
        return sh('docker', 'inspect', '--format', '{{.Image}}', f'{project}-web-1')

    def gated(host, path='/health'):
        return https(proxy_ip, host, path, user=f'{login["gate_user"]}:{login["password"]}')

    step('Update the staged Next.js app to a newly reviewed commit, then roll back')
    first_image, first_revision = running_image(preview['project']), release.revision
    newer = f'{REGISTRY}/reference-nextjs:acceptance-{SUFFIX}-2'
    # The next commit's build: the same app with a different image digest, so the running image proves which release is live.
    sh('docker', 'build', '-q', '--platform', 'linux/amd64', *network, '--label', f'org.opencontainers.image.revision={"2" * 40}',
       '-t', newer, str(ROOT / APP_ROOT))
    sh('docker', 'push', '-q', newer)
    release.publish('2' * 40, release.run + 1, digest(newer))
    with patch.dict(os.environ, {'VLYNTRO_APPLICATION_NAMESPACE': ZONE,
                                 'VLYNTRO_REPOSITORY_POLICY': json.dumps({SOURCE: release.trust})}):
        review = request('repository-review', owner='kingnazz', repo='vlyntro-deploy', branch='main', root=APP_ROOT,
                         instance=preview['instance'])
        request('repository-update', review=review['review'], instance=preview['instance'],
                confirmation=f'UPDATE {preview["project"]}')
    latest(preview['instance'], 'update')
    view = app(preview['instance'])
    assert (view['app']['version'], view['repository']['revision']) == ('2' * 40, '2' * 40), view['repository']
    updated_image = running_image(preview['project'])
    assert updated_image != first_image
    assert gated(staged_host)[0] == 200 and https(proxy_ip, staged_host, '/health')[0] == 401
    request('app-rollback', instance=preview['instance'], confirmation=f'ROLL BACK {preview["project"]}')
    latest(preview['instance'], 'rollback')
    assert running_image(preview['project']) == first_image
    assert app(preview['instance'])['repository']['revision'] == first_revision != '2' * 40
    assert gated(staged_host)[0] == 200
    print('   the reviewed commit replaced the running image behind the same gate; rollback restored the first image')

    step('Deploy a static Vite site through the same signed staging path')
    static_tag = f'{REGISTRY}/reference-static:acceptance-{SUFFIX}'
    sh('docker', 'build', '-q', '--platform', 'linux/amd64', *network, '-t', static_tag, str(ROOT / STATIC_ROOT))
    sh('docker', 'push', '-q', static_tag)
    static = GitHubRelease(digest(static_tag), framework='static', revision='3' * 40, run=release.run + 10)
    service.service_transport = lambda name: static.transport if name == 'GitHub' else services
    service.artifact_download = static.download
    with patch.dict(os.environ, {'VLYNTRO_APPLICATION_NAMESPACE': ZONE,
                                 'VLYNTRO_REPOSITORY_POLICY': json.dumps({SOURCE: static.trust})}):
        review = request('repository-review', owner='kingnazz', repo='vlyntro-deploy', branch='main', root=STATIC_ROOT)
        assert review['framework'] == 'static', review
        site_app = request('repository-deploy', review=review['review'], server='apps-01', slug='marketing')
        view, steps = deployed(site_app['instance'])
    site_host = view['app']['hostnames']['app']
    assert view['domains'][0]['ready'] and view['framework'] == 'Static site (Vite)', view['domains']
    assert https(proxy_ip, site_host, '/')[0] == 401
    login = request('reveal', instance=site_app['instance'])
    code, body = gated(site_host, '/pricing/plans')
    assert code == 200 and '<div id="root">' in body, (code, body[:200])
    assert gated(site_host, '/missing.png')[0] == 404
    assert instances.internal(instances.EDGE_PREFIX + site_app['project'])
    print('   gated HTTPS, client-side routes fall back to index.html, missing files are 404, own internal edge network')


if __name__ == '__main__':
    phase3.disposable_host()
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory).resolve())
