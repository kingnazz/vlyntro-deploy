"""Serve the fleet console with synthetic data, for design review and screenshots.

    python3 ops/preview.py --port 8090

Prints a signed test assertion. Requests must send it in the
Cf-Access-Jwt-Assertion header (the screenshot script does this). Nothing
here touches real servers; every value comes from fixtures.py.
"""
import argparse
import datetime as dt
import json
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
                            'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'transfer-out',
                                        'transfer-in', 'dns-check', 'resources', 'logs'],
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
    return server


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--port', type=int, default=8090)
    args = cli.parse_args()
    gate, token = access()
    base = Path(tempfile.mkdtemp(prefix='vlyntro-preview-'))
    service = executor.build(base, gate, None, base / 'backups', operations=False, local=False)
    request = lambda route, **fields: service.handle({'route': route, 'assertion': token, **fields})
    seed(service, base, request)
    control = base / 'control.sock'
    controller = executor.serve(control, executor.RequestHandler, service)
    threading.Thread(target=controller.serve_forever, daemon=True).start()
    handler = type('Preview', (app.Handler,), {'access': gate, 'control_socket': str(control), 'fleet_mode': True,
                                                'public_origin': f'http://127.0.0.1:{args.port}'})
    import os
    os.environ.setdefault('CSRF_SECRET', secrets.token_hex(32))
    (base / 'assertion').write_text(token)
    print(f'preview ready on http://127.0.0.1:{args.port}', flush=True)
    print(f'assertion file: {base / "assertion"}', flush=True)
    app.ThreadingHTTPServer(('127.0.0.1', args.port), handler).serve_forever()


if __name__ == '__main__':
    main()
