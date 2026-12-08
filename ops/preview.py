"""Serve the fleet console with synthetic data, for design review and screenshots.

    python3 ops/preview.py --port 8090

Prints a signed test assertion. Requests must send it in the
Cf-Access-Jwt-Assertion header (the screenshot script does this). Nothing
here touches real servers; every value comes from fixtures.py.
"""
import argparse
import datetime as dt
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

import agent as agent_module  # noqa: E402
import backups  # noqa: E402
import app  # noqa: E402
import executor  # noqa: E402
import fixtures  # noqa: E402
import fleet  # noqa: E402
import lifecycle  # noqa: E402
import promotion  # noqa: E402
from access import Access  # noqa: E402

OPERATOR = 'nazar@vlyntro.example'
AUDIENCE = 'f' * 64
DIGEST = '@sha256:' + '7c' * 32


def access():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda value: SimpleNamespace(key=key.public_key()))
    gate = Access('preview', AUDIENCE, 'viewer@vlyntro.example', OPERATOR, keys)
    stamp = int(time.time())
    token = jwt.encode({'email': OPERATOR, 'aud': [AUDIENCE], 'iss': gate.issuer, 'exp': stamp + 8 * 3600, 'iat': stamp,
                        'sub': 'preview', 'type': 'app'}, key, algorithm='RS256', headers={'kid': 'preview'})
    return gate, token


def policy(base, server, packaged):
    data = {'server': server, 'operations': True, 'projects': {}}
    if packaged:
        data['packages'] = {'root': f'/srv/vlyntro/projects', 'registries': ['ghcr.io/kingnazz/'],
                            'prefixes': ['demo-', 'crm-', 'dev-', 'site-', 'app-'],
                            'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'transfer-out',
                                        'transfer-in', 'dns-check', 'resources', 'logs', 'configure', 'upgrade', 'health-check'],
                            'caddy': {'container': 'vlyntro-caddy', 'sites': '/srv/vlyntro/caddy/sites'},
                            'archive_image': 'busybox' + DIGEST, 'max_projects': 25}
    path = base / f'{server}-policy.json'
    path.write_text(json.dumps(data))
    path.chmod(0o644)
    return path


def seed(service, base, request):
    socket = base / 'agent.sock'
    server = executor.serve(socket, executor.AgentRequestHandler, service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    agents = {}
    for host in ('vlyntro-core-01', 'northwind-vps', 'vlyntro-dev', 'arcsales-01'):
        spec = fixtures.SERVERS[host]
        request('register', host=host, label=spec['label'], environment=spec['environment'], provider=spec['provider'],
                location=spec['location'], purpose=spec['purpose'], address=spec['address'])
        code = request('enroll-code', server=host)
        agents[host] = agent_module.Agent(agent_module.State(base / host), policy(base, host, host in ('vlyntro-core-01', 'northwind-vps')),
                                          agent_module.UnixTransport(str(socket)), check_owner=False,
                                          collector=lambda host=host: fixtures.snapshot(host, int(time.time())))
        agents[host].enroll(host, code['code'], code['controller_fingerprint'])
    print('backfilling seven days of metrics…', flush=True)
    stamp = int(time.time())
    for host in agents:
        previous, last = None, None
        for at in list(range(stamp - 7 * 86400, stamp - 2 * 3600, 600)) + list(range(stamp - 2 * 3600, stamp, 60)):
            snapshot = fixtures.snapshot(host, at)
            if previous is not None:
                previous['elapsed'] = at - last
            service.fleet.metrics.record(host, at, fleet.points(snapshot, previous))
            previous, last = {'network': snapshot['network']}, at
        agents[host].telemetry()
    service.fleet.metrics.rollup()
    request('register', host='harbor-vps', label='Harbor Dental production', environment='production', provider='SSD Nodes',
            location='Seattle', purpose='Dedicated CRM for Harbor Point Dental')
    request('onboard-begin', server='harbor-vps')

    reference = (ROOT / 'ops/reference-crm/vlyntro-package.template.json').read_text()
    reference = reference.replace('IMAGE_DIGEST', 'ghcr.io/kingnazz/reference-crm' + DIGEST).replace('POSTGRES_DIGEST', 'postgres:17-alpine' + DIGEST)
    request('template-register', manifest=reference)
    request('template-register', manifest=(ROOT / 'docs/phase-3/packages/vlyntro-crm.json').read_text())
    people = [('Northwind Glass', 'Dana Reyes', 'dana@northwind.example', 'paid', 14),
              ('Harbor Point Dental', 'Dr. Mei Tanaka', 'office@harborpoint.example', 'demo', 2),
              ('Cedar Ridge Builders', 'Luis Ortega', 'luis@cedarridge.example', 'proposal', 9),
              ('Pine & Pixel', 'Ava Chen', 'ava@pinepixel.example', 'live', 0),
              ('Lumen Yoga Studio', 'Jordan Blake', 'hello@lumenyoga.example', 'prospect', 0)]
    ids = {}
    for company, contact, email, stage, days in people:
        customer = request('customer-create', company=company, contact=contact, email=email)
        ids[company] = customer
        if stage != 'prospect':
            demo = request('demo-create', customer=customer, template='reference-crm', days=str(max(days, 1)),
                           **{'branding.color': '#2A6F4E', 'module.pipeline': 'on', 'module.invoices': 'on'})
            with service.store.connection(write=True) as db:
                db.execute("UPDATE jobs SET status='succeeded', detail=? WHERE id=?", (f'{demo["project"]} is running Reference CRM 1.0.0', demo['job']))
                db.execute("UPDATE instances SET status='active', expires_at=? WHERE id=?",
                           (int(time.time()) + days * 86400 - 3600, demo['instance']))
                if stage == 'live':
                    db.execute("UPDATE instances SET status='retired' WHERE id=?", (demo['instance'],))
                    db.execute("INSERT INTO instances VALUES (?,?,?,?,'production','reference-crm','1.0.0','active',?,'{}',0,?,?,'','')",
                               (secrets.token_hex(8), customer, 'vlyntro-core-01', 'crm-pine-pixel',
                                json.dumps({'app': 'crm.pinepixel.example'}), int(time.time()) - 20 * 86400, int(time.time())))
                lifecycle.advance(db, service, customer, stage, OPERATOR, 'Recorded from the sales pipeline')
            ids[company + ':demo'] = demo['instance']
    plan = request('promotion-start', instance=ids['Northwind Glass:demo'], server='northwind-vps', mode='selective',
                   owner_email='dana@northwind.example')
    with service.store.connection(write=True) as db:
        fresh = promotion.load(db, plan)
        counts = {'settings': 2, 'customers': 2, 'deals': 1}
        notes = {'selection': ('Approved: configuration, customer. Synthetic demo records are always excluded.', {'counts': {**counts, 'excluded_synthetic': 10}}),
                 'export': ('Exported 2 settings, 2 customers, 1 deals, 10 excluded synthetic', {'counts': {**counts, 'excluded_synthetic': 10}}),
                 'transfer-out': ('Sent 1 file(s), 2935 bytes encrypted', {}), 'provision': ('crm-northwind-glass is running Reference CRM 1.0.0 (staged)', {}),
                 'transfer-in': ('Received and verified 1 file(s)', {}), 'import': ('Counts match: 2 settings, 2 customers, 1 deals', {'counts': counts}),
                 'verify': ('All application checks passed', {}), 'domain': ('Route and HTTPS active for crm.northwind.example', {})}
        for key, (detail, evidence) in notes.items():
            promotion.mark(fresh, key, 'done', detail, **evidence)
        fresh['data']['hostnames'] = {'app': 'crm.northwind.example'}
        promotion.save(db, fresh)
        db.execute("INSERT INTO instances VALUES (?,?,'northwind-vps','crm-northwind-glass','production','reference-crm','1.0.0','staged',?,'{}',0,?,?,'','')",
                   (secrets.token_hex(8), ids['Northwind Glass'], json.dumps({'app': 'crm.northwind.example'}), int(time.time()) - 3600, int(time.time())))
        for kind, company in (('proposal.accepted', 'Northwind Glass'), ('invoice.paid', 'Northwind Glass'), ('proposal.sent', 'Cedar Ridge Builders')):
            db.execute("INSERT INTO crm_events VALUES (?,?,?,?,'{}','applied')", ('evt_' + secrets.token_hex(6), int(time.time()) - 7200, kind, ids[company]))
    seed_backups(service)
    seed_infrastructure(service, request, ids)
    return server


def seed_infrastructure(service, request, ids):
    """Mock provider accounts (nothing leaves this process), a purchase awaiting approval, and hosting figures."""
    import provider_mocks
    mocks = {key: factory() for key, factory in provider_mocks.MOCKS.items()}
    service.provider_transport = lambda provider: mocks[provider]
    hetzner = request('provider-connect', provider='hetzner', label='Hetzner main project', token=provider_mocks.TOKEN)['connection']
    ssd = request('provider-connect', provider='ssdnodes', label='SSD Nodes account', token=provider_mocks.TOKEN)['connection']
    request('spending-settings', monthly_limit='60', server_limit='20')
    request('provision-quote', connection=hetzner, host='cedar-ridge-prod', label='Cedar Ridge production', region='hil', plan='cx32',
            image='ubuntu-24.04', environment='production', customer=ids['Cedar Ridge Builders'])
    request('server-link', host='vlyntro-core-01', connection=ssd, remote_id='1234')
    request('server-profile', host='vlyntro-core-01', monthly_cost='29.00', currency='USD', **{'class': 'shared'})
    request('server-profile', host='northwind-vps', owner='customer', customer=ids['Northwind Glass'], monthly_cost='19.00', currency='USD',
            renewal=time.strftime('%Y-%m-%d', time.gmtime(time.time() + 12 * 86400)), **{'class': 'production'})
    request('server-profile', host='vlyntro-dev', monthly_cost='12.00', currency='USD', **{'class': 'development'})
    for company, revenue in (('Northwind Glass', '249.00'), ('Pine & Pixel', '149.00'), ('Harbor Point Dental', '0.00')):
        request('customer-account', customer=ids[company], monthly_revenue=revenue, currency='USD')
    seed_applications(service, request, ids)


def seed_applications(service, request, ids):
    """A website from a GitHub repository (stand-in, nothing leaves this process), one live and one being deployed."""
    import base64
    import applications
    site = json.loads((ROOT / 'ops/reference-site/vlyntro-package.template.json').read_text().replace('SITE_VERSION', '1.1.0').replace(
        'SOURCE_REVISION', '2' * 40).replace('IMAGE_DIGEST', 'ghcr.io/kingnazz/reference-site' + DIGEST))
    older = {**site, 'version': '1.0.0', 'source': {**site['source'], 'revision': '1' * 40}}

    def stand_in(method, url, token, body=None):
        if '/commits/' in url:
            return 200, {'sha': '1' * 40}
        if '/contents/' in url:
            return 200, {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(json.dumps(older).encode()).decode()}
        if url.endswith('/zones?name=apps.vlyntro.test'):
            return 200, {'success': True, 'result': [{'id': 'a' * 32, 'name': 'apps.vlyntro.test', 'status': 'active'}]}
        return 404, {}
    service.service_transport = lambda name: stand_in
    request('source-connect', owner='kingnazz', repo='reference-site')
    request('template-register', manifest=json.dumps(site))
    request('zone-connect', zone='apps.vlyntro.test', token='c' * 40)
    live = request('app-deploy', template='reference-site', version='1.0.0', slug='harbor', customer=ids['Harbor Point Dental'],
                   environment='production', server='vlyntro-core-01', domain='harbor.apps.vlyntro.test', size='small')
    dev = request('app-deploy', template='reference-crm', slug='northwind', customer=ids['Northwind Glass'], environment='development',
                  server='vlyntro-core-01', domain='crm-dev.northwind.example', backups='off')
    at = int(time.time())
    with service.store.connection(write=True) as db:
        for instance, status in ((live['instance'], 'active'), (dev['instance'], 'active')):
            job = db.execute('SELECT job FROM instances WHERE id=?', (instance,)).fetchone()[0]
            db.execute("UPDATE jobs SET status='succeeded', detail='Installed' WHERE id=?", (job,))
            db.execute('UPDATE instances SET status=? WHERE id=?', (status, instance))
        steps = [{'key': 'provision', 'status': 'done', 'detail': 'site-harbor is running Reference website 1.0.0', 'at': at - 3000},
                 {'key': 'dns', 'status': 'done', 'detail': 'harbor.apps.vlyntro.test: record created', 'at': at - 2900},
                 {'key': 'https', 'status': 'done', 'detail': 'harbor.apps.vlyntro.test: healthy', 'at': at - 2800},
                 {'key': 'backups', 'status': 'done', 'detail': 'Backed up every 24 hours', 'at': at - 2700}]
        db.execute("UPDATE deployments SET status='succeeded', steps=?, created=?, updated=? WHERE instance=?",
                   (json.dumps(steps), at - 3600, at - 2700, live['instance']))
        steps = [{'key': 'provision', 'status': 'done', 'detail': 'dev-northwind is running Reference CRM 1.0.0', 'at': at - 300},
                 {'key': 'dns', 'status': 'running', 'detail': 'Create this record: crm-dev.northwind.example A 192.0.2.41', 'at': at - 60},
                 {'key': 'https', 'status': 'pending', 'detail': ''}, {'key': 'backups', 'status': 'pending', 'detail': ''}]
        db.execute("UPDATE deployments SET steps=? WHERE instance=?", (json.dumps(steps), dev['instance']))
        for kind, detail, offset in (('configure', 'Set SITE_NOTICE', 1800), ('go-live', 'Email, background jobs and webhooks enabled', 1500)):
            applications.history(db, live['instance'], kind, OPERATOR, detail, secrets.token_hex(16))
            db.execute("UPDATE deployments SET status='succeeded', created=?, updated=?, steps=? WHERE instance=? AND kind=?",
                       (at - offset, at - offset, json.dumps([{'key': 'run', 'status': 'done', 'detail': detail}]), live['instance'], kind))
        spec = json.loads(db.execute('SELECT spec FROM instances WHERE id=?', (live['instance'],)).fetchone()[0])
        db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps({**spec, 'secrets_set': ['SITE_NOTICE']}), live['instance']))


GITHUB_DRAFT = '9e1d4c7a2b6f0835'
STAGED_APP = '5a7e0c11b2d3e4f6'
PRODUCTION_APP = '6b8f1d22c3e4f5a7'


def seed_releases(service):
    """Phase 7: a staged repository app, its production copy on northwind-vps, and three releases (first, update, and an
    update that failed its health checks and was rolled back automatically). Synthetic rows only."""
    import importlib.util
    import applications
    import package
    import repositories
    spec = importlib.util.spec_from_file_location('reference_release', ROOT / 'ops/reference-nextjs/release.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repository, at = 'kingnazz/harbor-booking', int(time.time())
    revisions = ['3' * 40, '4' * 40, '5' * 40]
    with service.store.connection(write=True) as db:
        caps = json.loads(db.execute("SELECT capabilities FROM telemetry WHERE server='northwind-vps'").fetchone()[0])
        db.execute("UPDATE telemetry SET capabilities=? WHERE server='northwind-vps'",
                   (json.dumps({**caps, 'repository_release': True}),))
        db.execute("UPDATE servers SET address='192.0.2.88' WHERE host='northwind-vps'")
    evidence = {}
    for run, revision in enumerate(revisions, start=7101):
        release = module.release(repository, revision, run, 'ghcr.io/kingnazz/harbor-booking' + DIGEST, root='')
        manifest = package.validate(release['manifest'])
        with service.store.connection(write=True) as db:
            applications.register_release(db, manifest, package.digest(manifest), OPERATOR)
        trusted = applications.trusted_policy(service, repository)
        evidence[revision] = {'repository': repository, 'branch': 'main', 'root': '', 'revision': revision, 'run': run,
                              'image': manifest['images']['web'], 'manifest_digest': package.digest(manifest),
                              'policy_digest': repositories.policy_digest(trusted), 'framework': 'nextjs'}
    name = manifest['name']
    staged_spec = {'branding': {}, 'modules': [], 'gate': True, 'sample_data': False, 'category': 'app', 'login_email': 'owner@x.test',
                   'gate_user': 'harbor', 'repository': evidence[revisions[2]], 'releases': evidence,
                   'deploy': {'size': 'standard', 'backups': 'off', 'dns': 'managed', 'environment': 'development'}}
    prod_spec = {'branding': {}, 'modules': [], 'gate': False, 'sample_data': False, 'category': 'app', 'login_email': 'owner@x.test',
                 'gate_user': 'harbor', 'repository': evidence[revisions[1]], 'releases': evidence, 'production_release': 'r3',
                 'production_history': revisions[:2], 'promoted_from': STAGED_APP,
                 'deploy': {'size': 'standard', 'backups': 'daily', 'dns': 'manual', 'environment': 'production'}}
    with service.store.connection(write=True) as db:
        db.execute("INSERT INTO instances VALUES (?,'','vlyntro-core-01','dev-harbor-booking','development',?,?,'active',?,?,0,?,?,'','')",
                   (STAGED_APP, name, revisions[2], json.dumps({'app': f'harbor-booking-stage-{STAGED_APP}.apps.vlyntro.test'}),
                    json.dumps(staged_spec), at - 7200, at - 600))
        db.execute("INSERT INTO instances VALUES (?,'','northwind-vps','app-harbor-booking','production',?,?,'active',?,?,0,?,?,'','')",
                   (PRODUCTION_APP, name, revisions[1], json.dumps({'app': 'book.harbor-dental.example'}), json.dumps(prod_spec),
                    at - 86400 * 3, at - 1200))
        done = lambda key, detail: {'key': key, 'status': 'done', 'detail': detail, 'at': at - 900}
        applications.deployment(db, STAGED_APP, 'deploy', ['provision', 'dns', 'https', 'backups'], OPERATOR, 'Staged from GitHub')
        db.execute("UPDATE deployments SET status='succeeded', steps=? WHERE instance=?",
                   (json.dumps([done('provision', 'Running'), done('dns', 'Record created'), done('https', 'Authenticated health 200'),
                                {'key': 'backups', 'status': 'skipped', 'detail': 'No backups for staging'}]), STAGED_APP))
        applications.deployment(db, PRODUCTION_APP, 'deploy', ['provision', 'dns', 'https', 'backups'], OPERATOR, 'Promoted to production')
        db.execute("UPDATE deployments SET status='succeeded', steps=? WHERE instance=?",
                   (json.dumps([done('provision', 'app-harbor-booking is running'), done('dns', 'book.harbor-dental.example A 192.0.2.88'),
                                done('https', 'Public certificate, health 200'), done('backups', 'Backed up every 24 hours')]), PRODUCTION_APP))
        checks = [{'key': key, 'ok': True, 'detail': detail} for key, detail in (
            ('staging', 'Ran healthy on staging'), ('approval', 'Repository approval and pinned workflow unchanged'),
            ('server', 'Northwind production accepts reviewed releases'), ('capacity', '256 MiB fits: 2,940 MiB free'),
            ('backups', 'Off-host backups are configured'), ('domains', 'Production hostnames are free'))]
        label = {'preflight': 'Preflight checks', 'deploy': 'Create, route and verify the production instance',
                 'activate': 'Activate (background jobs, email and webhooks on)', 'upgrade': 'Replace the running release',
                 'verify': 'Verify HTTPS and health from the server', 'revert': 'Return to the previous release'}
        rows = [('r1', 'first', revisions[0], '', 'active', [('preflight', 'done', '11 checks passed'),
                 ('deploy', 'done', 'provision: done; dns: done; https: done; backups: done'), ('activate', 'done', 'Went live')],
                 f'{revisions[0][:12]} is live on northwind-vps', 86400 * 3),
                ('r2', 'update', revisions[1], revisions[0], 'active', [('preflight', 'done', '10 checks passed'),
                 ('upgrade', 'done', f'Updated from {revisions[0][:12]} to {revisions[1][:12]}'), ('verify', 'done', 'book.harbor-dental.example: healthy')],
                 f'{revisions[1][:12]} is live on northwind-vps', 86400),
                ('r3', 'update', revisions[2], revisions[1], 'rolled back', [('preflight', 'done', '10 checks passed'),
                 ('upgrade', 'done', f'Updated from {revisions[1][:12]} to {revisions[2][:12]}'),
                 ('verify', 'failed', 'Not healthy after 10 checks: book.harbor-dental.example: public 502'),
                 ('revert', 'done', f'Rolled back from {revisions[2][:12]} to {revisions[1][:12]}')],
                 f'{revisions[2][:12]} was not healthy, so {revisions[1][:12]} was restored and verified to start.', 1200)]
        for ident, kind, revision, previous, state, steps, detail, age in rows:
            steps = [{'key': key, 'label': label[key], 'status': status, 'detail': text, 'at': at - age,
                      **({'checks': checks} if key == 'preflight' else {})} for key, status, text in steps]
            db.execute('INSERT INTO production_releases (id, application, source, repository, revision, manifest_digest, server, '
                       'project, hostnames, kind, strategy, state, steps, generation, job, previous, recovery_point, lock, actor, '
                       "detail, created, updated) VALUES (?,?,?,?,?,?,'northwind-vps','app-harbor-booking',?,?,'stop-first',?,?,3,'',?,'',"
                       'NULL,?,?,?,?)',
                       (ident, PRODUCTION_APP, STAGED_APP, repository, revision, evidence[revision]['manifest_digest'],
                        json.dumps({'app': 'book.harbor-dental.example'}), kind, state, json.dumps(steps), previous, OPERATOR,
                        detail, at - age, at - age + 300))


def seed_github(service):
    """Connect GitHub with synthetic rows: a sealed throwaway key, listed repositories, approvals and one open draft.
    Refresh now fails harmlessly here: the stand-in transport answers GitHub with 404."""
    import hashlib
    import applications
    import github_app
    import release_kit
    from cryptography.hazmat.primitives import serialization
    northwind = release_kit.runner_name('kingnazz/northwind-portal')
    os.environ.setdefault('VLYNTRO_GITHUB_RUNNERS', json.dumps([
        {'runner': 'vlyntro-deploy-mac-studio', 'label': 'vlyntro-deploy-mac-studio-linux-arm64'},
        {'runner': 'harbor-booking-mac-studio', 'label': 'harbor-booking-linux-arm64', 'repositories': ['kingnazz/harbor-booking']},
        {'runner': northwind, 'label': northwind, 'repositories': ['kingnazz/northwind-portal']}]))
    os.environ.setdefault('VLYNTRO_GITHUB_IMAGE_PREFIXES', 'ghcr.io/kingnazz/')
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    at = int(time.time())
    workflow = (ROOT / '.github/workflows/reference-nextjs.yml').read_bytes()
    blob = hashlib.sha1(f'blob {len(workflow)}\0'.encode() + workflow).hexdigest()
    repos = [(1472467021, 'kingnazz/vlyntro-deploy', 0, 0, 0, 3600), (880101, 'kingnazz/harbor-booking', 1, 0, 0, 7200),
             (880102, 'kingnazz/northwind-portal', 1, 0, 0, 900), (880106, 'kingnazz/tide-tracker', 1, 0, 0, 1500),
             (880103, 'kingnazz/field-notes', 0, 0, 0, 86400 * 3),
             (880104, 'kingnazz/next-auth-fork', 0, 1, 0, 86400 * 20), (880105, 'kingnazz/old-landing', 0, 0, 1, 86400 * 200)]
    template = release_kit.workflow('kingnazz/northwind-portal', 'main', 'nextjs', northwind, 'ghcr.io/kingnazz/northwind-portal')
    next_files = {'package.json': json.dumps({'scripts': {'build': 'next build', 'start': 'next start'}, 'engines': {'node': '24.x'},
                                               'dependencies': {'next': '16.0.4', 'react': '19.2.0'}}),
                  'next.config.mjs': "export default { output: 'standalone' };", 'Dockerfile': 'EXPOSE 3000',
                  '.env.example': 'DATABASE_URL=\nRESEND_API_KEY=\nNEXT_PUBLIC_SITE_URL=\n'}
    next_names = ['package.json', 'package-lock.json', 'next.config.mjs', 'Dockerfile', '.env.example', 'app', 'public', '.github']
    ran = {'status': 'completed', 'conclusion': 'success', 'commit': '6' * 40, 'created': at - 800}
    scans = {
        'kingnazz/vlyntro-deploy': release_kit.detect(['requirements.txt', 'Dockerfile', 'app.py'],
                                                      {'requirements.txt': 'PyJWT==2.15.1\n', 'Dockerfile': 'EXPOSE 8080'}),
        'kingnazz/harbor-booking': release_kit.detect(next_names, next_files, '# changed', None),
        'kingnazz/northwind-portal': {**release_kit.detect(next_names, next_files, template, ('nextjs', northwind)),
                                      'template': {'framework': 'nextjs', 'label': northwind}, 'run': ran},
        'kingnazz/tide-tracker': release_kit.detect(['package.json', 'package-lock.json', 'app', 'public', 'README.md'],
                                                    {'package.json': next_files['package.json']}),
        'kingnazz/field-notes': release_kit.detect(['package.json', 'package-lock.json', 'server.js', 'src', 'index.html'],
                                                   {'package.json': json.dumps({'scripts': {'build': 'vite build && tsc -p server',
                                                                                            'start': 'node server.js'},
                                                                                'dependencies': {'vite': '7.1.0', 'express': '5.1.0'}}),
                                                    '.env.example': 'SESSION_SECRET=\nVITE_MAP_TOKEN=\n'}),
    }
    scans['kingnazz/field-notes']['ai'] = {
        'framework': 'unsupported', 'summary': 'A Vite and React front end with a small Express API in server.js that stores notes '
        'in SQLite. The API needs a writable disk, which Deploy does not provide yet.', 'root': '', 'package_manager': 'npm',
        'build': 'vite build && tsc -p server', 'start': 'node server.js', 'port': 3000, 'env': ['SESSION_SECRET'],
        'build_env': ['VITE_MAP_TOKEN'], 'changes': [
            'Move the notes API to a hosted database, or keep this app off Deploy for now.',
            'If the API is optional, build the front end alone with vite build and serve dist/ with serve.mjs.',
            'Add the generated Dockerfile and release workflow for a static Vite site.'],
        'confidence': 'medium', 'commit': '7' * 40, 'model': release_kit.MODEL, 'input': 6120, 'output': 812,
        'cost': release_kit.cost(6120, 812), 'files': ['.env.example', 'package.json'], 'actor': OPERATOR, 'at': at - 3000}
    for name, value in scans.items():
        value.setdefault('commit', '6' * 40)
    trusted = lambda workflow_path, job, runner, label, image, digest: {
        'repository_id': 0, 'branch': 'main', 'workflow': workflow_path, 'blob': digest, 'job': job, 'runner': runner,
        'label': label, 'image': image, 'framework': 'nextjs'}
    approvals = [('kingnazz/vlyntro-deploy', 1472467021, trusted('.github/workflows/reference-nextjs.yml', 'Build and publish Next.js reference',
                                                                  'vlyntro-deploy-mac-studio', 'vlyntro-deploy-mac-studio-linux-arm64',
                                                                  'ghcr.io/kingnazz/vlyntro-deploy-nextjs-reference', blob), 'current'),
                 ('kingnazz/harbor-booking', 880101, trusted('.github/workflows/release.yml', 'Build and publish',
                                                              'harbor-booking-mac-studio', 'harbor-booking-linux-arm64',
                                                              'ghcr.io/kingnazz/harbor-booking', '4' * 40), 'changed')]
    with service.store.connection(write=True) as db:
        db.execute('INSERT INTO github_app (id, app_id, installation, account, account_id, selection, permissions, secret, actor, '
                   'created, synced, attempted) VALUES (1,?,?,?,?,?,?,?,?,?,?,?)',
                   (1203344, 61119876, 'kingnazz', 1001, 'all', json.dumps(dict(sorted(github_app.PERMISSIONS.items()))),
                    applications.seal(service, *github_app.SEAL, key), OPERATOR, at - 86400, at - 240, at - 240))
        for ident, name, private, fork, archived, ago in repos:
            db.execute('INSERT INTO github_repositories VALUES (?,?,?,?,?,?,?,1,?,?,?)',
                       (ident, name, private, fork, archived, 'main', at - ago, at - 240, json.dumps(scans.get(name, {})),
                        at - 240 if name in scans else 0))
        db.execute('INSERT INTO github_ai VALUES (1,?,?,?)',
                   (applications.seal(service, *github_app.AI_SEAL, 'sk-ant-preview-' + 'x' * 40), OPERATOR, at - 86400))
        for name, ident, policy, state in approvals:
            db.execute('INSERT INTO repository_approvals VALUES (?,?,?,?,?,?,?,?)',
                       (name, ident, json.dumps({**policy, 'repository_id': ident}, sort_keys=True), '2' * 40, state, at - 240,
                        OPERATOR, at - 86400 * 2))
        draft = {'repository_id': 880102, 'repository': 'kingnazz/northwind-portal', 'name': 'kingnazz/northwind-portal',
                 'branch': 'main', 'commit': '5' * 40, 'workflow': release_kit.WORKFLOW_PATH,
                 'blob': github_app.blob_of(template.encode()), 'text': template, 'jobs': github_app.job_names(template)}
        db.execute('INSERT INTO github_drafts VALUES (?,?,?,?)', (GITHUB_DRAFT, OPERATOR, at + 86400, json.dumps(draft)))


def seed_backups(service):
    """Synthetic backup history: three protected CRMs (one failing), restore tests and the controller's own backups."""
    at = int(time.time())
    with service.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('backups.settings', ?)", (json.dumps({
            'servers_url': 'https://nas.tailnet-example.ts.net:8000', 'maintenance_url': 'https://nas.tailnet-example.ts.net:8001',
            'registrar_url': 'https://nas.tailnet-example.ts.net:8002', 'restic_image': 'restic/restic@sha256:' + '0' * 64,
            'webhook_url': 'https://hooks.example/vlyntro-backups'}),))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('backups.usage', ?)", (json.dumps({
            'total': 4 * 2 ** 40, 'free': int(3.12 * 2 ** 40), 'measured': at - 900,
            'repositories': {'r-5d1c0e9a2b11': 61 * 2 ** 20, 'r-a83f22c4d901': 9 * 2 ** 20, 'r-c07b6e1f3a44': 148 * 2 ** 20,
                             'deploy-1f2e3d4c5b6a': 3 * 2 ** 20}}),))
    backups.save_secret_values(service, {'maintenance_password': 'm' * 43, 'webhook_secret': 'w' * 43})
    crms = [('vlyntro-core-01', 'crm-pine-pixel', 'r-5d1c0e9a2b11', 14, 0, ''),
            ('northwind-vps', 'crm-northwind-glass', 'r-a83f22c4d901', 1, 0, ''),
            ('vlyntro-dev', 'vlyntro-crm', 'r-c07b6e1f3a44', 9, 2, 'restic failed: Fatal: unable to open repository at rest:https://***@nas: '
                                                                     'server response unexpected: 401 Unauthorized')]
    with service.store.connection(write=True) as db:
        for server, project, user, days, failures, detail in crms:
            db.execute('INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) '
                       "VALUES (?,?,?,?,?,'active',?)", (server, project, user, backups.seal(service, 'x' * 43, 'rest:' + user),
                                                          backups.seal(service, 'y' * 43, 'repo:' + user), at - days * 86400))
            last = at - (1 + failures) * 86400 + 2 * 3600
            db.execute('INSERT INTO backup_policies (server, project, schedule, retention, verify_every, enabled, updated, last_run, '
                       "last_verify, every, last_success, failures, detail) VALUES (?,?,'interval',?,?,1,?,?,?,86400,?,?,?)",
                       (server, project, json.dumps({'last': 3, 'daily': 14, 'weekly': 8, 'monthly': 12}), 7 * 86400, at,
                        at - 4 * 3600 if failures else last, at - 2 * 86400, last, failures, detail))
            rows = 1840 if project == 'crm-pine-pixel' else 212 if project == 'crm-northwind-glass' else 5260
            for day in range(days):
                created = last - day * 86400
                snapshot = secrets.token_hex(32)
                origin = 'pre-deploy' if day == 3 else 'manual' if day == 6 else 'scheduled'
                db.execute('INSERT INTO backups (id, server, project, created, status, bytes, manifest, location, origin, job, snapshot, '
                           "seconds, added, files) VALUES (?,?,?,?,'succeeded',?,?,'primary',?,'',?,?,?,?)",
                           (secrets.token_hex(8), server, project, created, 58 * 2 ** 20 + day * 2 ** 18,
                            json.dumps({'tables': 14, 'rows': rows - day * 9}), origin, snapshot, 21.4 + day % 5 * 3.1,
                            (4 * 2 ** 20 if day == days - 1 else 310 * 2 ** 10 + day * 7000), 412 + day))
                if day in (0, 7) and days > 1:
                    passed = not (failures and day == 0)
                    db.execute('INSERT INTO restore_tests VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                               (secrets.token_hex(8), snapshot, server, project, 'isolated', created + 1800, 'passed' if passed else 'failed',
                                34.2, 'Restore test passed: 4 of 4 checks', json.dumps([
                                    {'check': 'configuration and secrets restored', 'ok': True, 'detail': 'generated.json, instance.json, package.json'},
                                    {'check': 'volume files readable from the repository', 'ok': True, 'detail': '412 files, 18 MB'},
                                    {'check': 'database restores into an isolated server', 'ok': True, 'detail': '14 tables'},
                                    {'check': 'row counts match the recovery point', 'ok': passed, 'detail': f'{rows - day * 9} rows'}]), ''))
                    db.execute("UPDATE backups SET verified=?, verify_status=? WHERE snapshot=?", (created + 1800, 'passed' if passed else 'failed', snapshot))
        for day in range(7):
            db.execute('INSERT INTO backups (id, server, project, created, status, bytes, manifest, location, origin, job, snapshot, seconds, added, files) '
                       "VALUES (?,'controller',?,?,'succeeded',?,'{}','primary','controller','',?,2.3,?,3)",
                       (secrets.token_hex(8), backups.CONTROLLER_PROJECT, at - day * 86400 - 5400, 3 * 2 ** 20, secrets.token_hex(32), 90 * 2 ** 10))
        for offset, (action, project, outcome) in enumerate((('backup-offsite', 'crm-pine-pixel', 'succeeded'),
                                                              ('backup-offsite', 'vlyntro-crm', 'failed'),
                                                              ('restore-test', 'crm-pine-pixel', 'succeeded'),
                                                              ('controller-backup', backups.CONTROLLER_PROJECT, 'succeeded'),
                                                              ('backup-maintenance', 'backup:vlyntro-core-01:crm-pine-pixel', 'succeeded'))):
            db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server, args) "
                       "VALUES (?,?,?,?,?,?,?,?,?,'{}')", (secrets.token_hex(16), 'system:backup', project, action, outcome,
                                                           at - offset * 2400 - 600, at - offset * 2400 - 300, '', 'controller'))


def seed_app_metrics(service):
    """Per-application CPU and memory for the seeded instances, whose projects the fixture snapshots do not run.

    The first one stops for three hours three days ago, so the uptime strip shows a partial day.
    """
    import math
    with service.store.connection() as db:
        rows = [tuple(row) for row in db.execute("SELECT server, project FROM instances WHERE status IN ('active','staged')")]
    stamp, metrics = int(time.time()), service.fleet.metrics
    for index, (server, project) in enumerate(rows):
        gap = (stamp - 3 * 86400, stamp - 3 * 86400 + 3 * 3600) if index == 0 else (0, 0)
        for at in list(range(stamp - 7 * 86400, stamp - 2 * 3600, 600)) + list(range(stamp - 2 * 3600, stamp, 60)):
            if gap[0] <= at < gap[1]:
                continue
            wave = math.sin(at / 86400 * 2 * math.pi + index)
            metrics.record(server, at, [('p:' + project, 'cpu', max(0.5, 6 + index * 2 + 5 * wave)),
                                        ('p:' + project, 'mem', (180 + index * 40 + 30 * wave) * 1024 * 1024)])
    with metrics.connection() as db:
        db.execute('DELETE FROM rollup_cursor')  # Roll the new history up from its start.
    metrics.rollup()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--port', type=int, default=8090)
    args = cli.parse_args()
    gate, token = access()
    base = Path(tempfile.mkdtemp(prefix='vlyntro-preview-'))
    service = executor.build(base, gate, None, base / 'backups', operations=False, local=False)
    request = lambda route, **fields: service.handle({'route': route, 'assertion': token, **fields})
    seed(service, base, request)
    seed_app_metrics(service)
    seed_github(service)
    seed_releases(service)
    control = base / 'control.sock'
    controller = executor.serve(control, executor.RequestHandler, service)
    threading.Thread(target=controller.serve_forever, daemon=True).start()
    handler = type('Preview', (app.Handler,), {'access': gate, 'control_socket': str(control), 'fleet_mode': True,
                                                'public_origin': f'http://127.0.0.1:{args.port}'})
    os.environ.setdefault('CSRF_SECRET', secrets.token_hex(32))
    (base / 'assertion').write_text(token)
    print(f'preview ready on http://127.0.0.1:{args.port}', flush=True)
    print(f'assertion file: {base / "assertion"}', flush=True)
    app.ThreadingHTTPServer(('127.0.0.1', args.port), handler).serve_forever()


if __name__ == '__main__':
    main()
