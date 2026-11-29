"""Phase 5 stages 6 and 7: deploying and managing applications on the package path.

Every application is a packaged instance (see docs/phase-3/package-contract.md): CRMs, websites and custom
applications alike. GitHub repositories enter as packages their own CI built and published by digest; Deploy reads
the manifest and never builds on a server. A deployment is the existing ``provision`` job followed by a pipeline the
controller advances on its own: DNS (created through a connected Cloudflare zone, or checked until it points at the
server), HTTPS and health from the server itself, then backups. Production starts staged; going live stays a separate
approval, exactly as in the demo-to-production promotion.

Management reuses the same agent: ``configure`` for declared secrets (write-only), ``upgrade`` for updates and
rollbacks by digest (with a recovery point first), ``suspend``/``resume`` for archiving, and provisioning from a
recovery point for development clones on the same server.
"""
import base64
import json
import re
import secrets
import time
import urllib.parse

import backups
import lifecycle
import package
import providers
import vault
from control import ControlError

CATEGORIES = {'crm': 'CRM', 'website': 'Website', 'app': 'Custom application'}
ENVIRONMENTS = {'production': ('production', 'production'), 'demo': ('demo', 'demo'), 'development': ('development', 'demo')}
PREFIXES = {'demo': 'demo-', 'development': 'dev-'}
CATEGORY_PREFIX = {'crm': 'crm-', 'website': 'site-', 'app': 'app-'}
SIZES = {'small': 'Small', 'standard': 'Standard', 'large': 'Large'}
BACKUP_CHOICES = {'daily': 86400, 'six-hourly': 6 * 3600, 'off': 0}
OWNER = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')
REPO = re.compile(r'[A-Za-z0-9._-]{1,100}')
REF = re.compile(r'[A-Za-z0-9._/-]{1,100}')
PATH = re.compile(r'[A-Za-z0-9._/-]{1,200}\.json')
ZONE = re.compile(r'(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+')
SECRET_NAME = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
HEALTH_ATTEMPTS = 30
GITHUB = 'https://api.github.com'
CLOUDFLARE = 'https://api.cloudflare.com/client/v4'
ACTIVE = ('provisioning', 'waiting for server', 'active', 'staged', 'suspended', 'archived')


def now():
    return int(time.time())


text = lifecycle.text


def audit(executor, db, actor, server, project, action, event, detail=''):
    lifecycle.audit(executor, db, actor, server, project, action, event, detail)


def category(manifest):
    return manifest.get('category', 'crm')


# Sealed tokens for GitHub and Cloudflare: same treatment as provider tokens ------------------------------

def seal(executor, kind, key, token):
    blob = vault.seal_bytes(json.dumps({'token': token}).encode(), backups.recipients(executor), {kind: key})
    return base64.b64encode(blob).decode()


def unseal(executor, kind, key, blob):
    if not blob:
        return ''
    plain, _ = vault.open_bytes(base64.b64decode(blob), executor.fleet.identity.box, context={kind: key})
    return json.loads(plain)['token']


def transport(executor, service):
    factory = getattr(executor, 'service_transport', None)
    return factory(service) if factory else providers.HttpTransport()


def call(executor, service, base, method, path, token, body=None, query=None, ok=(200,)):
    url = base + path + ('?' + urllib.parse.urlencode(query) if query else '')
    try:
        status, payload = transport(executor, service)(method, url, token, body)
    except (OSError, ValueError) as error:
        if method != 'GET':
            raise ControlError(f'No answer from {service} after the request was sent. Check it there before trying again.') from error
        raise ControlError(f'{service} could not be reached') from error
    if status not in ok:
        if status in (401, 403):
            raise ControlError(f'{service} refused the token')
        if status == 404:
            raise ControlError(f'{service} has no such resource, or the token cannot see it')
        raise ControlError(f'{service} refused the request ({status})')
    return payload


# GitHub: packages published by a repository's own CI ----------------------------------------------------

def github_manifest(executor, row, token):
    """The commit a ref points to and the package manifest file at exactly that commit."""
    base = f'/repos/{row["owner"]}/{row["repo"]}'
    commit = call(executor, 'GitHub', GITHUB, 'GET', f'{base}/commits/{urllib.parse.quote(row["ref"], safe="/")}', token)
    sha = commit.get('sha', '') if isinstance(commit, dict) else ''
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ControlError('GitHub did not return a commit for that branch or tag')
    content = call(executor, 'GitHub', GITHUB, 'GET', f'{base}/contents/{urllib.parse.quote(row["path"], safe="/")}', token,
                   query={'ref': sha})
    if not isinstance(content, dict) or content.get('type') != 'file' or content.get('encoding') != 'base64':
        raise ControlError(f'{row["path"]} is not a file in that commit')
    try:
        raw = base64.b64decode(content.get('content', ''), validate=False)
        if len(raw) > 128 * 1024:
            raise ControlError('The package manifest is larger than 128 KiB')
        manifest = package.validate(json.loads(raw))
    except ValueError as error:
        raise ControlError(f'{row["path"]} is not a valid package manifest: {error}') from error
    source = manifest.get('source') or {}
    if str(source.get('repository', '')).lower() != f'{row["owner"]}/{row["repo"]}'.lower():
        raise ControlError('The manifest names a different source repository. Deploy only accepts packages built by '
                           'the repository they come from.')
    return sha, manifest


def register(executor, actor, manifest):
    """Register a manifest version unless that exact version is already registered."""
    existing = None
    with executor.store.connection() as db:
        existing = db.execute('SELECT digest FROM templates WHERE name=? AND version=?', (manifest['name'], manifest['version'])).fetchone()
    if existing:
        if existing[0] != package.digest(manifest):
            raise ControlError(f'{manifest["name"]} {manifest["version"]} is already registered with different contents. '
                               'Publish a new version.')
        return False
    lifecycle.register_template(executor, actor, {'manifest': json.dumps(manifest)})
    return True


def connect_source(executor, actor, request):
    owner, repo = text(request, 'owner', 39, True), text(request, 'repo', 100, True)
    ref, path = text(request, 'ref', 100) or 'main', text(request, 'path', 200) or 'vlyntro-package.json'
    if not OWNER.fullmatch(owner) or not REPO.fullmatch(repo) or repo in ('.', '..'):
        raise ControlError('Enter the repository as owner and name, for example kingnazz and vlyntro-crm')
    if not REF.fullmatch(ref) or '..' in ref or not PATH.fullmatch(path) or '..' in path:
        raise ControlError('Use a branch or tag name and a .json path inside the repository')
    token = request.get('token') if isinstance(request.get('token'), str) else ''
    token = token.strip()
    if token and not re.fullmatch(r'[A-Za-z0-9_]{20,255}', token):
        raise ControlError('Paste the GitHub token exactly as GitHub shows it, or leave it empty for a public repository')
    row = {'owner': owner, 'repo': repo, 'ref': ref, 'path': path}
    sha, manifest = github_manifest(executor, row, token)
    source_id = secrets.token_hex(8)
    added = register(executor, actor, manifest)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM package_sources WHERE owner=? AND repo=? AND path=?', (owner, repo, path)).fetchone():
            raise ControlError('This repository is already connected')
        db.execute("INSERT INTO package_sources (id, owner, repo, ref, path, secret, status, revision, name, version, checked, "
                   "detail, actor, created) VALUES (?,?,?,?,?,?,'connected',?,?,?,?,?,?,?)",
                   (source_id, owner, repo, ref, path, seal(executor, 'github', source_id, token) if token else '', sha,
                    manifest['name'], manifest['version'], now(), f'{manifest["title"]} {manifest["version"]}', actor, now()))
        audit(executor, db, actor, 'controller', f'{owner}/{repo}', 'package source', 'connected',
              f'{manifest["name"]} {manifest["version"]} at {sha[:12]}' + ('' if added else ' (already registered)'))
    return {'source': source_id, 'name': manifest['name'], 'version': manifest['version']}


def refresh_source(executor, actor, request):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM package_sources WHERE id=?', (text(request, 'source', 16, True),)).fetchone()
    if row is None:
        raise ControlError('Package source not found')
    row = dict(row)
    sha, manifest = github_manifest(executor, row, unseal(executor, 'github', row['id'], row['secret']))
    if manifest['name'] != row['name']:
        raise ControlError(f'The repository now publishes {manifest["name"]}, not {row["name"]}')
    added = register(executor, actor, manifest)
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE package_sources SET revision=?, version=?, checked=?, detail=? WHERE id=?',
                   (sha, manifest['version'], now(), f'{manifest["title"]} {manifest["version"]}', row['id']))
        audit(executor, db, actor, 'controller', f'{row["owner"]}/{row["repo"]}', 'package source',
              'new version' if added else 'checked', f'{manifest["version"]} at {sha[:12]}')
    return {'source': row['id'], 'version': manifest['version'], 'new': added}


# Cloudflare: DNS records for connected zones -----------------------------------------------------------------

def connect_zone(executor, actor, request):
    zone = text(request, 'zone', 253, True).lower().rstrip('.')
    token = request.get('token') if isinstance(request.get('token'), str) else ''
    token = token.strip()
    if not ZONE.fullmatch(zone):
        raise ControlError('Enter the domain as it appears in Cloudflare, for example vlyntro.com')
    if not re.fullmatch(r'[A-Za-z0-9_-]{30,80}', token):
        raise ControlError('Paste a Cloudflare API token with DNS edit permission for this zone')
    found = call(executor, 'Cloudflare', CLOUDFLARE, 'GET', '/zones', token, query={'name': zone})
    result = [item for item in (found.get('result') or []) if item.get('name') == zone] if isinstance(found, dict) else []
    if len(result) != 1 or not re.fullmatch(r'[0-9a-f]{32}', str(result[0].get('id', ''))):
        raise ControlError(f'The token cannot see the {zone} zone')
    zone_id = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM dns_zones WHERE zone=?', (zone,)).fetchone():
            raise ControlError('This zone is already connected')
        db.execute("INSERT INTO dns_zones (id, zone, zone_id, secret, status, checked, actor, created) VALUES (?,?,?,?,?,?,?,?)",
                   (zone_id, zone, result[0]['id'], seal(executor, 'dns', zone_id, token), result[0].get('status', 'active'),
                    now(), actor, now()))
        audit(executor, db, actor, 'controller', zone, 'dns zone', 'connected')
    return {'zone': zone_id}


def zone_for(executor, hostname):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM dns_zones')]
    matches = [row for row in rows if hostname == row['zone'] or hostname.endswith('.' + row['zone'])]
    return max(matches, key=lambda row: len(row['zone'])) if matches else None


def ensure_record(executor, zone, hostname, address):
    """Create an A record pointing at the server, or accept one that already does. Never changes or deletes a record."""
    token = unseal(executor, 'dns', zone['id'], zone['secret'])
    path = f'/zones/{zone["zone_id"]}/dns_records'
    existing = call(executor, 'Cloudflare', CLOUDFLARE, 'GET', path, token, query={'type': 'A', 'name.exact': hostname})
    records = existing.get('result') or [] if isinstance(existing, dict) else []
    if records:
        contents = sorted({item.get('content') for item in records})
        if contents == [address]:
            return 'already points to the server'
        raise ControlError(f'{hostname} already points to {", ".join(map(str, contents))}. Deploy never changes an existing record; '
                           'update it in Cloudflare or choose another domain.')
    created = call(executor, 'Cloudflare', CLOUDFLARE, 'POST', path, token,
                   {'type': 'A', 'name': hostname, 'content': address, 'ttl': 1, 'proxied': False,
                    'comment': 'Managed by Vlyntro Deploy'}, ok=(200, 201))
    if not isinstance(created, dict) or not created.get('success', True):
        raise ControlError('Cloudflare did not create the record')
    return 'record created'


# The deployment wizard ---------------------------------------------------------------------------------

def deployment(db, instance_id, kind, steps, actor, detail=''):
    deploy_id = secrets.token_hex(8)
    db.execute("INSERT INTO deployments (id, instance, kind, status, steps, detail, actor, created, updated) "
               "VALUES (?,?,?,'running',?,?,?,?,?)",
               (deploy_id, instance_id, kind, json.dumps([{'key': key, 'status': 'pending', 'detail': ''} for key in steps]),
                detail, actor, now(), now()))
    return deploy_id


def server_choice(executor, value, project):
    """An online server that accepts the project, or a server Deploy bought that is still being set up."""
    if value.startswith('purchase:'):
        with executor.store.connection() as db:
            row = db.execute("SELECT host, status FROM provisions WHERE id=?", (value.split(':', 1)[1][:16],)).fetchone()
        if row is None or row['status'] not in ('approved', 'creating', 'created'):
            raise ControlError('Choose a purchase that is approved or created')
        return row['host'], True
    lifecycle.capable(executor, value, project)
    return value, False


def address_of(executor, host):
    row = next((item for item in executor.fleet.servers() if item['host'] == host), None)
    return (row or {}).get('address', '')


def deploy(executor, actor, request):
    name, version = text(request, 'template', 40, True), text(request, 'version', 40)
    manifest = lifecycle.template(executor, name, version)
    environment = text(request, 'environment', 20) or 'production'
    if environment not in ENVIRONMENTS:
        raise ControlError('Choose production, demo or development')
    kind, profile = ENVIRONMENTS[environment]
    slug = package.slugify(text(request, 'slug', 30, True))
    prefix = PREFIXES.get(environment) or CATEGORY_PREFIX[category(manifest)]
    project = prefix + slug
    customer_id = text(request, 'customer', 16)
    company = lifecycle.customer(executor, customer_id)['company'] if customer_id else 'Vlyntro'
    server, waiting = server_choice(executor, text(request, 'server', 80, True), project)
    domain = text(request, 'domain', 200).lower().rstrip('.') or f'{slug}.{lifecycle.setting(executor, "demo_domain")}'
    if not package.HOSTNAME.fullmatch(domain):
        raise ControlError('Enter the domain as a hostname, for example crm.northwind.example')
    roles = manifest['public']['roles']
    primary = manifest['public']['primary']
    hostnames = {role: domain if role == primary else f'{role}.{domain}' for role in roles}
    size = text(request, 'size', 10) or 'standard'
    if size not in SIZES:
        raise ControlError('Choose a size')
    backup_choice = text(request, 'backups', 12) or ('daily' if environment == 'production' else 'off')
    if backup_choice not in BACKUP_CHOICES or (environment == 'production' and backup_choice == 'off'):
        raise ControlError('Production is always backed up: choose daily or every six hours')
    dns_mode = 'cloudflare' if zone_for(executor, domain) and request.get('dns', 'on') in ('on', 'true', True) else 'manual'
    branding = {key: text(request, f'branding.{key}', 200) for key in manifest['branding']}
    branding = {key: value for key, value in branding.items() if value}
    if 'company' in manifest['branding'] and not branding.get('company'):
        branding['company'] = company
    modules = [key for key in manifest['modules'] if request.get(f'module.{key}') in ('on', 'true', True)]
    instance = package.check_instance(manifest, {'profile': profile, 'project': project, 'branding': branding, 'modules': modules,
                                                 'hostnames': hostnames, 'size': size,
                                                 **({'activation': 'staged'} if profile == 'production' else {})})
    login_email = text(request, 'login_email', 120) or f'owner@{domain}'
    if not lifecycle.EMAIL.fullmatch(login_email):
        raise ControlError('Enter a valid login email')
    login = {'email': login_email, 'password': secrets.token_urlsafe(18), 'gate_user': slug[:24]}
    gate = profile == 'demo'
    instance_id, job = secrets.token_hex(8), secrets.token_hex(16)
    steps = ['provision', 'dns', 'https', 'backups']
    spec = {'branding': branding, 'modules': modules, 'gate': gate, 'sample_data': environment == 'demo',
            'login_email': login_email, 'gate_user': login['gate_user'], 'category': category(manifest),
            'deploy': {'size': size, 'backups': backup_choice, 'dns': dns_mode, 'environment': environment}}
    with executor.store.connection(write=True) as db:
        if customer_id and not db.execute('SELECT 1 FROM customers WHERE id=?', (customer_id,)).fetchone():
            raise ControlError('Customer not found')
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (server, project)).fetchone():
            raise ControlError(f'{project} already exists on {server}. Choose another short name.')
        if db.execute(f"SELECT 1 FROM instances WHERE hostnames LIKE ? AND status IN {ACTIVE}", (f'%"{domain}"%',)).fetchone():
            raise ControlError(f'{domain} is already used by another application')
        db.execute("INSERT INTO instances VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'')",
                   (instance_id, customer_id, server, project, kind, manifest['name'], manifest['version'],
                    'waiting for server' if waiting else 'provisioning', json.dumps(hostnames), json.dumps(spec),
                    now() + 14 * 86400 if environment == 'demo' else 0, now(), now(), job))
        lifecycle.stash(db, instance_id, 'login', {**login, 'url': f'https://{domain}'}, actor, executor.fleet.identity.box_public)
        deploy_id = deployment(db, instance_id, 'deploy', steps, actor,
                               f'{manifest["title"]} {manifest["version"]} for {company}, {environment}')
        db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
        audit(executor, db, actor, server, project, 'deployment', 'requested', f'{manifest["title"]} {manifest["version"]} → {domain}')
    if not waiting:
        queue_provision(executor, actor, instance_id)
    return {'instance': instance_id, 'deployment': deploy_id, 'project': project, 'server': server, 'waiting': waiting}


def queue_provision(executor, actor, instance_id):
    row = lifecycle.instance_row(executor, instance_id)
    manifest = lifecycle.template(executor, row['template'], row['version'])
    spec = row['spec']
    with executor.store.connection() as db:
        stashed = db.execute("SELECT sealed FROM reveals WHERE instance=? AND purpose='login' ORDER BY created DESC LIMIT 1",
                             (instance_id,)).fetchone()
    login = {'email': spec['login_email'], 'password': secrets.token_urlsafe(18), 'gate_user': spec['gate_user']}
    if stashed:
        plain, _ = vault.open_bytes(base64.b64decode(stashed[0]), executor.fleet.identity.box, context={'reveal': 'login'})
        login = {key: value for key, value in json.loads(plain).items() if key in ('email', 'password', 'gate_user')}
    profile = ENVIRONMENTS[spec['deploy']['environment']][1]
    instance = package.check_instance(manifest, {'profile': profile, 'project': row['project'], 'branding': spec['branding'],
                                                 'modules': spec['modules'], 'hostnames': row['hostnames'],
                                                 'size': spec['deploy']['size'],
                                                 **({'activation': 'staged'} if profile == 'production' else {})})
    sealed = lifecycle.seal_for(lifecycle.box_key(executor, row['server']), login, row['job'], 'login')
    args = {'manifest': manifest, 'instance': instance, 'login': sealed, 'gate': spec['gate'], 'sample_data': spec['sample_data']}
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'provision', args,
                                    f'Deploying {manifest["title"]} {manifest["version"]}', row['job'])
    if queued is None:
        raise ControlError('Another job is active for this project')
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE instances SET status='provisioning', updated=? WHERE id=?", (now(), instance_id))
        mark(db, instance_id, 'provision', 'running', 'Provisioning on ' + row['server'])


# The pipeline after provisioning ----------------------------------------------------------------------------

def current(db, instance_id, kind='deploy'):
    row = db.execute("SELECT * FROM deployments WHERE instance=? AND kind=? ORDER BY created DESC LIMIT 1",
                     (instance_id, kind)).fetchone()
    return dict(row) if row else None


def mark(db, instance_id, key, status, detail='', kind='deploy'):
    row = current(db, instance_id, kind)
    if row is None:
        return
    steps = json.loads(row['steps'])
    for step in steps:
        if step['key'] == key:
            step.update(status=status, detail=detail[:300], at=now())
    overall = ('failed' if any(step['status'] == 'failed' for step in steps) else
               'succeeded' if all(step['status'] in ('done', 'skipped') for step in steps) else 'running')
    db.execute('UPDATE deployments SET steps=?, status=?, updated=? WHERE id=?', (json.dumps(steps), overall, now(), row['id']))


def step_of(row, key):
    return next((step for step in json.loads(row['steps']) if step['key'] == key), {})


def job_status(db, job_id):
    row = db.execute('SELECT status, detail, result FROM jobs WHERE id=?', (job_id,)).fetchone()
    return (row['status'], row['detail'], json.loads(row['result'] or '{}')) if row else ('missing', '', {})


def pump(executor):
    """Advance every running deployment one step. Cheap when there is nothing to do."""
    with executor.store.connection() as db:
        running = [dict(row) for row in db.execute(
            "SELECT d.*, i.server, i.project, i.status AS instance_status, i.hostnames, i.spec, i.job AS provision_job "
            "FROM deployments d JOIN instances i ON i.id = d.instance WHERE d.status='running' AND d.kind='deploy'")]
    for row in running:
        try:
            advance(executor, row)
        except ControlError as error:
            with executor.store.connection(write=True) as db:
                pending = next((step['key'] for step in json.loads(row['steps']) if step['status'] in ('pending', 'running')), None)
                if pending:
                    mark(db, row['instance'], pending, 'failed', str(error))


def advance(executor, row):
    instance_id, server, project = row['instance'], row['server'], row['project']
    spec, hostnames = json.loads(row['spec']), json.loads(row['hostnames'])
    choice = spec.get('deploy', {})
    actor = row['actor']
    if row['instance_status'] == 'waiting for server':
        try:
            lifecycle.capable(executor, server, project)
        except ControlError:
            return
        queue_provision(executor, actor, instance_id)
        return
    provision = step_of(row, 'provision')
    if provision.get('status') in ('pending', 'running'):
        with executor.store.connection(write=True) as db:
            status, detail, _ = job_status(db, row['provision_job'])
            if status == 'succeeded':
                mark(db, instance_id, 'provision', 'done', detail)
            elif status in ('failed', 'needs review', 'cancelled'):
                mark(db, instance_id, 'provision', 'failed', detail)
            elif provision.get('status') == 'pending':
                mark(db, instance_id, 'provision', 'running', 'Provisioning on ' + server)
        return
    if provision.get('status') != 'done':
        return
    dns = step_of(row, 'dns')
    if dns.get('status') in ('pending', 'running'):
        advance_dns(executor, row, choice, hostnames, dns)
        return
    https = step_of(row, 'https')
    if https.get('status') in ('pending', 'running'):
        advance_health(executor, row, https)
        return
    if step_of(row, 'backups').get('status') == 'pending':
        configure_backups(executor, row, choice)


def advance_dns(executor, row, choice, hostnames, step):
    address = address_of(executor, row['server'])
    names = sorted(set(hostnames.values()))
    if choice.get('dns') == 'cloudflare' and not step.get('created'):
        if not address:
            raise ControlError('Record the server’s public address so DNS can point to it')
        notes = []
        for host in names:
            zone = zone_for(executor, host)
            if zone is None:
                raise ControlError(f'No connected zone covers {host}')
            notes.append(f'{host}: {ensure_record(executor, zone, host, address)}')
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'dns', 'running', '; '.join(notes))
            current_row = current(db, row['instance'])
            steps = json.loads(current_row['steps'])
            for item in steps:
                if item['key'] == 'dns':
                    item['created'] = True
            db.execute('UPDATE deployments SET steps=? WHERE id=?', (json.dumps(steps), current_row['id']))
            audit(executor, db, row['actor'], row['server'], row['project'], 'dns', 'records ensured', '; '.join(notes))
        return
    check = step.get('job')
    with executor.store.connection(write=True) as db:
        if check:
            status, detail, result = job_status(db, check)
            if status in ('queued', 'dispatched', 'running'):
                return
            if status == 'succeeded' and result.get('ready'):
                mark(db, row['instance'], 'dns', 'done', detail)
                return
            if step.get('at', 0) > now() - 60:
                return
    if not address:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'dns', 'running', 'Waiting for the server’s public address')
        return
    job = executor.store.enqueue('system:deploy', row['server'], row['project'], 'dns-check',
                                 {'hostnames': names, 'expected': [address]}, 'Checking DNS for ' + ', '.join(names))
    if job:
        with executor.store.connection(write=True) as db:
            record = ', '.join(f'{host} A {address}' for host in names)
            mark(db, row['instance'], 'dns', 'running',
                 'Checking that DNS points to the server' if choice.get('dns') == 'cloudflare' else f'Create this record: {record}')
            set_step(db, row['instance'], 'dns', job=job)


def set_step(db, instance_id, key, kind='deploy', **values):
    row = current(db, instance_id, kind)
    steps = json.loads(row['steps'])
    for item in steps:
        if item['key'] == key:
            item.update(values)
    db.execute('UPDATE deployments SET steps=? WHERE id=?', (json.dumps(steps), row['id']))


def advance_health(executor, row, step):
    check = step.get('job')
    with executor.store.connection(write=True) as db:
        if check:
            status, detail, result = job_status(db, check)
            if status in ('queued', 'dispatched', 'running'):
                return
            if status == 'succeeded' and result.get('healthy'):
                mark(db, row['instance'], 'https', 'done', detail)
                return
            if step.get('attempts', 0) >= HEALTH_ATTEMPTS:
                mark(db, row['instance'], 'https', 'failed', f'Not healthy after {HEALTH_ATTEMPTS} checks: {detail}')
                return
            if step.get('at', 0) > now() - 30:
                return
    job = executor.store.enqueue('system:deploy', row['server'], row['project'], 'health-check', {}, 'Checking HTTPS and health')
    if job:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'https', 'running', 'Checking HTTPS and the health path from the server')
            set_step(db, row['instance'], 'https', job=job, attempts=step.get('attempts', 0) + 1)


def configure_backups(executor, row, choice):
    every = BACKUP_CHOICES.get(choice.get('backups', 'off'), 0)
    if not every:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'backups', 'skipped', 'No backups for this environment')
        return
    if not backups.configured(executor):
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'backups', 'skipped', 'Not protected: no backup server is configured yet. Set it up under Settings.')
        return
    policy = backups.policy_row(executor, row['server'], row['project'])
    if policy is None:
        if json.loads(row['spec']).get('deploy', {}).get('environment') != 'production':
            backups.protect_now(executor, row['actor'], {'server': row['server'], 'project': row['project']})
        return  # Production is protected automatically when it is provisioned; the policy appears shortly.
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE backup_policies SET every=?, updated=? WHERE server=? AND project=?', (every, now(), row['server'], row['project']))
        mark(db, row['instance'], 'backups', 'done', f'Backed up every {every // 3600} hours')


# Stage 7: managing an application -------------------------------------------------------------------------

def managed(executor, instance_id, states=('active', 'staged', 'suspended')):
    row = lifecycle.instance_row(executor, instance_id)
    if row['status'] not in states:
        raise ControlError(f'This application is {row["status"]}')
    return row


def history(db, instance_id, kind, actor, detail, job, steps=('run',)):
    deploy_id = deployment(db, instance_id, kind, steps, actor, detail)
    db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
    return deploy_id


def set_secrets(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True))
    manifest = lifecycle.template(executor, row['template'], row['version'])
    declared = {name: entry for name, entry in manifest['env'].items() if entry.get('supply')}
    values = {}
    for key, value in request.items():
        if key.startswith('secret.') and isinstance(value, str) and value.strip():
            name = key[len('secret.'):]
            if name not in declared or not SECRET_NAME.fullmatch(name):
                raise ControlError(f'{name} is not a variable this package declares')
            values[name] = value.strip()
    remove = [name for name in str(request.get('remove', '')).split(',') if name.strip()]
    remove = [name.strip() for name in remove]
    if set(remove) - set(declared):
        raise ControlError('Only declared variables can be removed')
    if not values and not remove:
        raise ControlError('Enter at least one value to set or choose one to remove')
    job = secrets.token_hex(16)
    sealed = lifecycle.seal_for(lifecycle.box_key(executor, row['server']), values, job, 'supplied') if values else None
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'configure', {'supplied': sealed, 'remove': remove},
                                    'Updating ' + ', '.join(sorted(values) + [f'removing {name}' for name in remove]), job)
    if queued is None:
        raise ControlError('Another job is active for this application')
    labels = lambda names: ', '.join(declared[name].get('label', name) for name in sorted(names))
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'configure', actor, ('Changed ' + labels(values) if values else '') + (('; removed ' + labels(remove)) if remove else ''), job)
    return {'job': job}


def versions(executor, name):
    with executor.store.connection() as db:
        return [dict(item) for item in db.execute("SELECT version, digest, at FROM templates WHERE name=? AND status='active' ORDER BY at DESC, rowid DESC",
                                                  (name,))]


def update(executor, actor, request, rollback=False):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    target = text(request, 'version', 40, True)
    if target == row['version']:
        raise ControlError(f'{row["project"]} already runs {target}')
    manifest = lifecycle.template(executor, row['template'], target)
    job = secrets.token_hex(16)
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'upgrade', {'manifest': manifest, 'rollback': rollback},
                                    f'{"Rolling back" if rollback else "Updating"} {row["version"]} → {target}', job)
    if queued is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'rollback' if rollback else 'update', actor, f'{row["version"]} → {target}', job)
    return {'job': job}


def rollback(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    if str(request.get('confirmation', '')).strip() != f'ROLL BACK {row["project"]}':
        raise ControlError(f'Type ROLL BACK {row["project"]} to roll back')
    with executor.store.connection() as db:
        last = db.execute("SELECT detail FROM deployments WHERE instance=? AND kind='update' AND status='succeeded' "
                          "ORDER BY created DESC LIMIT 1", (row['id'],)).fetchone()
    if last is None:
        raise ControlError('There is no earlier update to roll back')
    previous = last[0].split(' → ')[0]
    return update(executor, actor, {'instance': row['id'], 'version': previous}, rollback=True)


def upgraded(db, job, status, result):
    """Record the version an instance runs once the agent reports, and close its history entry."""
    if status == 'succeeded' and result.get('package'):
        version = result['package'].split('@', 1)[1]
        db.execute('UPDATE instances SET version=?, updated=? WHERE server=? AND project=? AND status IN (?, ?)',
                   (version, now(), job['server'], job['project'], 'active', 'staged'))


def finished(db, job, status, result):
    row = db.execute('SELECT id, instance, kind FROM deployments WHERE job=?', (job['id'],)).fetchone()
    if row is None or row['kind'] == 'deploy':
        return
    detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
    final = 'succeeded' if status == 'succeeded' else 'needs review' if status == 'needs review' else 'failed'
    steps = [{'key': 'run', 'status': 'done' if final == 'succeeded' else 'failed', 'detail': detail[:300], 'at': now()}]
    db.execute('UPDATE deployments SET status=?, steps=?, updated=? WHERE id=?', (final, json.dumps(steps), now(), row['id']))
    if row['kind'] == 'configure' and status == 'succeeded':
        instance = db.execute('SELECT spec FROM instances WHERE id=?', (row['instance'],)).fetchone()
        spec = json.loads(instance['spec'])
        spec['secrets_set'] = sorted(result.get('variables', []))
        db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps(spec), row['instance']))
    if row['kind'] == 'go-live' and status == 'succeeded':
        db.execute("UPDATE instances SET status='active', updated=? WHERE id=?", (now(), row['instance']))
    if row['kind'] in ('archive', 'unarchive') and status == 'succeeded':
        target = 'archived' if row['kind'] == 'archive' else json.loads(
            db.execute('SELECT spec FROM instances WHERE id=?', (row['instance'],)).fetchone()['spec']).get('before_archive', 'active')
        db.execute('UPDATE instances SET status=?, updated=? WHERE id=?', (target, now(), row['instance']))


def clone(executor, actor, request):
    """A development copy on the same server, from the source's latest recovery point. The source's backup
    credentials never leave the server that already holds them; production-supplied values are not copied."""
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged', 'suspended', 'archived'))
    repository = backups.repository_row(executor, row['server'], row['project'])
    points = backups.recovery_points(executor, row['server'], row['project'])
    if repository is None or not points:
        raise ControlError('Back this application up first; a clone is made from its latest recovery point')
    slug = package.slugify(text(request, 'slug', 30) or row['project'].split('-', 1)[1] + '-copy')
    project = 'dev-' + slug
    lifecycle.capable(executor, row['server'], project)
    manifest = lifecycle.template(executor, row['template'], row['version'])
    domain = text(request, 'domain', 200).lower() or f'{slug}.{lifecycle.setting(executor, "demo_domain")}'
    if not package.HOSTNAME.fullmatch(domain):
        raise ControlError('Enter the domain as a hostname')
    hostnames = {role: domain if role == manifest['public']['primary'] else f'{role}.{domain}' for role in manifest['public']['roles']}
    instance = package.check_instance(manifest, {'profile': 'demo', 'project': project, 'branding': row['spec'].get('branding', {}),
                                                 'modules': row['spec'].get('modules', []), 'hostnames': hostnames})
    job, clone_id = secrets.token_hex(16), secrets.token_hex(8)
    spec = {**{key: value for key, value in row['spec'].items() if key not in ('secrets_set', 'deploy', 'before_archive')},
            'gate': False, 'cloned_from': row['id'], 'deploy': {'environment': 'development', 'size': 'small', 'backups': 'off',
                                                                'dns': 'manual'}}
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (row['server'], project)).fetchone():
            raise ControlError(f'{project} already exists. Choose another short name.')
        db.execute("INSERT INTO instances VALUES (?,?,?,?,'development',?,?,'provisioning',?,?,0,?,?,?,'')",
                   (clone_id, row['customer'], row['server'], project, manifest['name'], manifest['version'], json.dumps(hostnames),
                    json.dumps(spec), now(), now(), job))
        deploy_id = deployment(db, clone_id, 'deploy', ['provision', 'dns', 'https', 'backups'], actor,
                               f'Development copy of {row["project"]} from recovery point {points[0]["snapshot"][:8]}')
        db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
        audit(executor, db, actor, row['server'], project, 'clone', 'requested', f'from {row["project"]}')
    sealed = backups.agent_credentials(executor, repository, row['server'], job)
    queued = executor.store.enqueue(actor, row['server'], project, 'provision',
                                    {'manifest': manifest, 'instance': instance, 'gate': False, 'sample_data': False, 'clone': True,
                                     'restore': sealed, 'restore_snapshot': points[0]['snapshot']},
                                    f'Development copy of {row["project"]}', job)
    if queued is None:
        raise ControlError('Another job is active for this project')
    with executor.store.connection(write=True) as db:
        mark(db, clone_id, 'provision', 'running', 'Restoring the copy on ' + row['server'])
    return {'instance': clone_id, 'job': job}


def archive(executor, actor, request):
    """Stop the application and show a paused notice; data and volumes stay. Production needs a recent recovery point."""
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged', 'suspended'))
    if str(request.get('confirmation', '')).strip() != f'ARCHIVE {row["project"]}':
        raise ControlError(f'Type ARCHIVE {row["project"]} to archive')
    if row['kind'] == 'production':
        points = backups.recovery_points(executor, row['server'], row['project'])
        if not points or points[0]['created'] < now() - 86400:
            raise ControlError('Take a backup first: production is archived only with a recovery point from the last 24 hours')
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'suspend', {}, 'Archiving', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        spec = {**row['spec'], 'before_archive': row['status']}
        db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps(spec), row['id']))
        history(db, row['id'], 'archive', actor, 'Archived; data kept', job)
    return {'job': job}


def unarchive(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('archived',))
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'resume', {}, 'Restoring from the archive', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'unarchive', actor, 'Unarchived', job)
    return {'job': job}


def go_live(executor, actor, request):
    """A production application deployed staged: turn on email, background jobs and webhooks. Typed, with a recovery point first."""
    row = managed(executor, text(request, 'instance', 16, True), ('staged',))
    if row['spec'].get('promotion'):
        raise ControlError('This CRM came from a demo: go live from its promotion, which also retires the demo')
    if str(request.get('confirmation', '')).strip() != f'GO LIVE {row["project"]}':
        raise ControlError(f'Type GO LIVE {row["project"]} to go live')
    manifest = lifecycle.template(executor, row['template'], row['version'])
    missing = [entry.get('label', name) for name, entry in manifest['env'].items()
               if entry.get('supply') and entry.get('required') and name not in row['spec'].get('secrets_set', [])]
    if missing:
        raise ControlError('Set these first: ' + ', '.join(missing))
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'go-live', {}, 'Going live', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'go-live', actor, 'Email, background jobs and webhooks enabled', job)
    return {'job': job}


def check_health(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    job = executor.store.enqueue(actor, row['server'], row['project'], 'health-check', {}, 'Checking HTTPS and health')
    if job is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'health', actor, 'Health check', job)
    return {'job': job}


# Views ------------------------------------------------------------------------------------------------------

def summarize(row):
    return {key: row[key] for key in ('id', 'customer', 'server', 'project', 'kind', 'template', 'version', 'status', 'created', 'updated')} | {
        'hostnames': json.loads(row['hostnames']), 'category': json.loads(row['spec']).get('category', 'crm')}


def apps_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [summarize(dict(row)) for row in db.execute(
            "SELECT * FROM instances WHERE status NOT IN ('retired', 'replaced', 'deleted') ORDER BY updated DESC LIMIT 200")]
        names = {row['id']: row['company'] for row in db.execute('SELECT id, company FROM customers')}
        latest = {}
        for row in db.execute("SELECT instance, kind, status, steps, updated FROM deployments ORDER BY created"):
            latest[row['instance']] = {'kind': row['kind'], 'status': row['status'], 'updated': row['updated']}
        health = {}
        for row in db.execute("SELECT instance, status, steps FROM deployments WHERE kind IN ('deploy', 'health') ORDER BY created"):
            steps = json.loads(row['steps'])
            https = next((step for step in steps if step['key'] in ('https', 'run')), {})
            if https.get('status') in ('done', 'failed'):
                health[row['instance']] = 'healthy' if https['status'] == 'done' else 'unhealthy'
    for row in rows:
        row['company'] = names.get(row['customer'], 'Vlyntro')
        row['latest'] = latest.get(row['id'])
        row['health'] = health.get(row['id'], 'unknown')
    with executor.store.connection() as db:
        sources = [{key: item[key] for key in ('id', 'owner', 'repo', 'ref', 'path', 'name', 'version', 'revision', 'checked', 'detail')}
                   for item in db.execute('SELECT * FROM package_sources ORDER BY created')]
        zones = [{key: item[key] for key in ('id', 'zone', 'status', 'checked')} for item in db.execute('SELECT * FROM dns_zones')]
    templates = lifecycle.templates(executor)
    for item in templates:
        manifest = lifecycle.template(executor, item['name'], item['version'])
        item['category'] = category(manifest)
        item['database'] = bool(manifest.get('database'))
    labels = {item['host']: item['label'] for item in executor.fleet.servers()}
    with executor.store.connection() as db:
        recent = [dict(item) for item in db.execute(
            "SELECT d.id, d.instance, d.kind, d.status, d.detail, d.created, i.customer, i.template, i.server FROM deployments d "
            "JOIN instances i ON i.id = d.instance ORDER BY d.created DESC LIMIT 60")]
    for item in recent:
        item['company'] = names.get(item['customer'], 'Vlyntro')
        item['server_label'] = labels.get(item['server'], item['server'])
    return {'apps': rows, 'sources': sources, 'zones': zones, 'templates': templates, 'servers': labels, 'recent': recent}


def app_view(executor, actor, operator, request):
    row = lifecycle.instance_row(executor, text(request, 'instance', 16, True))
    manifest = lifecycle.template(executor, row['template'], row['version'])
    with executor.store.connection() as db:
        deployments = [dict(item) for item in db.execute('SELECT * FROM deployments WHERE instance=? ORDER BY created DESC LIMIT 50',
                                                         (row['id'],))]
        company = (db.execute('SELECT company FROM customers WHERE id=?', (row['customer'],)).fetchone() or ['Vlyntro'])[0]
        clones = [dict(item) for item in db.execute("SELECT id, project, status FROM instances WHERE spec LIKE ?",
                                                    (f'%"cloned_from": "{row["id"]}"%',))]
    for item in deployments:
        item['steps'] = json.loads(item['steps'])
        if not operator:
            item['actor'] = ''
    declared = [{'name': name, 'label': entry.get('label', name), 'required': bool(entry.get('required')),
                 'set': name in row['spec'].get('secrets_set', [])}
                for name, entry in manifest['env'].items() if entry.get('supply')]
    points = backups.recovery_points(executor, row['server'], row['project'])
    policy = backups.policy_row(executor, row['server'], row['project'])
    return {'app': {**{key: value for key, value in row.items() if key != 'spec'}, 'company': company,
                    'category': category(manifest), 'spec': {key: value for key, value in row['spec'].items() if key in (
                        'deploy', 'cloned_from', 'branding', 'modules', 'promotion')}},
            'title': manifest['title'], 'database': manifest.get('database', {}).get('engine', '') if manifest.get('database') else '',
            'versions': versions(executor, row['template']), 'deployments': deployments, 'secrets': declared,
            'server_label': next((item['label'] for item in executor.fleet.servers() if item['host'] == row['server']), row['server']),
            'backups': {'points': len(points), 'latest': points[0]['created'] if points else 0,
                        'every': policy['every'] if policy else 0}, 'clones': clones}


def install(executor, state_dir):
    executor.views.update(apps=apps_view, app=app_view)
    executor.operator_routes.update({
        'source-connect': connect_source, 'source-refresh': refresh_source, 'zone-connect': connect_zone, 'app-deploy': deploy,
        'app-secrets': set_secrets, 'app-update': lambda executor, actor, request: update(executor, actor, request),
        'app-rollback': rollback, 'app-clone': clone, 'app-archive': archive, 'app-unarchive': unarchive, 'app-health': check_health,
        'app-go-live': go_live})
    for action in ('configure', 'upgrade'):
        executor.job_actions.setdefault(action, {'timeout': 1800})
    executor.job_actions.setdefault('health-check', {'timeout': 180})
    executor.fleet.completions['upgrade'] = upgraded
    executor.fleet.observers.append(finished)
    executor.pumps.append(pump)
