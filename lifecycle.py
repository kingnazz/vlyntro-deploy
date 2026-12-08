"""Controller side of the Demo-to-Production lifecycle: templates, customers, demos and CRM events."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time

import package
import vault
from control import ControlError
from fleet import presence

STAGES = ('prospect', 'demo', 'proposal', 'won', 'paid', 'onboarding', 'live', 'paused', 'lost', 'churned')
FORWARD = ('prospect', 'demo', 'proposal', 'won', 'paid', 'onboarding', 'live')
SALE_CLOSED = ('won', 'paid', 'onboarding', 'live')
EVENT_STAGES = {'proposal.sent': 'proposal', 'proposal.accepted': 'won', 'invoice.paid': 'paid',
                'customer.lost': 'lost', 'subscription.cancelled': 'churned'}
REVEAL_LIFETIME = 24 * 3600
EVENT_TOLERANCE = 300
EMAIL = re.compile(r'[^\s@,]+@[^\s@,]+\.[^\s@,]+')
DEFAULTS = {'demo_domain': 'demo.vlyntro.com', 'demo_days': 14, 'demo_server': '', 'archive_after_days': 30}


def now():
    return int(time.time())


def text(request, key, limit=200, required=False):
    value = request.get(key)
    value = value.strip()[:limit] if isinstance(value, str) else ''
    if required and not value:
        raise ControlError(f'{key.replace("_", " ").capitalize()} is required')
    return value


def setting(executor, key):
    with executor.store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', ('lifecycle.' + key,)).fetchone()
    return json.loads(row[0]) if row else DEFAULTS[key]


def audit(executor, db, actor, server, project, action, event, detail=''):
    executor.store.record(db, {'id': project, 'actor': actor or 'system', 'server': server, 'project': project,
                               'action': action}, event, detail)


# Templates -----------------------------------------------------------------

def register_template(executor, actor, request):
    raw = request.get('manifest')
    if not isinstance(raw, str) or len(raw) > 128 * 1024:
        raise ControlError('Paste the package manifest JSON (at most 128 KiB)')
    try:
        manifest = package.validate(json.loads(raw))
    except ValueError as error:
        raise ControlError('The manifest is not valid JSON') from error
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM templates WHERE name=? AND version=?', (manifest['name'], manifest['version'])).fetchone():
            raise ControlError('This template version is already registered. Publish a new version instead.')
        owner = source_of(manifest)
        for (existing,) in db.execute('SELECT manifest FROM templates WHERE name=?', (manifest['name'],)):
            if source_of(json.loads(existing)) != owner:
                # Otherwise another repository could publish a "newer version" of an application it does not own and
                # be offered as its update, with that application's data and secrets.
                raise ControlError(f'{manifest["name"]} belongs to another source. Choose a different package name.')
        db.execute("INSERT INTO templates VALUES (?,?,?,?,?,'active',?,?)",
                   (manifest['name'], manifest['version'], manifest['title'], json.dumps(manifest), package.digest(manifest),
                    actor, now()))
        audit(executor, db, actor, 'controller', manifest['name'], 'template', 'registered', manifest['version'])
    return {'name': manifest['name'], 'version': manifest['version']}


def source_of(manifest):
    return str((manifest.get('source') or {}).get('repository', '')).lower()


def template(executor, name, version=''):
    with executor.store.connection() as db:
        if version:
            row = db.execute("SELECT * FROM templates WHERE name=? AND version=? AND status='active'", (name, version)).fetchone()
        else:
            row = db.execute("SELECT * FROM templates WHERE name=? AND status='active' ORDER BY at DESC LIMIT 1", (name,)).fetchone()
    if row is None:
        raise ControlError('Choose an active template')
    return package.validate(json.loads(row['manifest']))


def templates(executor):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT name, version, title, manifest, digest, status, at FROM templates ORDER BY name, at DESC')]
    out = []
    for row in rows:
        if package.REPOSITORY_PACKAGE.fullmatch(row['name']):
            continue
        manifest = json.loads(row.pop('manifest'))
        row.update(branding=manifest.get('branding', {}), modules=manifest.get('modules', {}),
                   roles=manifest['public']['roles'], promotion=manifest.get('promotion', {}).get('modes', ['clean']),
                   login=manifest.get('login', {}).get('mode', 'gate'), source=manifest.get('source', {}),
                   supplied=[{'name': name, 'label': entry['label'], 'secret': bool(entry.get('secret'))}
                             for name, entry in manifest['env'].items() if entry.get('supply')])
        out.append(row)
    return out


# Customers -----------------------------------------------------------------

def create_customer(executor, actor, request):
    company = text(request, 'company', 80, required=True)
    email = text(request, 'email', 120)
    if email and not EMAIL.fullmatch(email):
        raise ControlError('Enter a valid contact email')
    customer = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        db.execute('INSERT INTO customers VALUES (?,?,?,?,?,?,?,?,?)',
                   (customer, company, text(request, 'contact', 80), email, 'prospect', text(request, 'crm_ref', 64),
                    text(request, 'notes', 500), now(), now()))
        audit(executor, db, actor, 'controller', customer, 'customer', 'created', company)
    return customer


def customer(executor, customer_id):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM customers WHERE id=?', (customer_id,)).fetchone()
    if row is None:
        raise ControlError('Customer not found')
    return dict(row)


def advance(db, executor, customer_id, stage, actor, reason):
    """Move a customer forward. Manual overrides may move anywhere but need a reason."""
    row = db.execute('SELECT stage FROM customers WHERE id=?', (customer_id,)).fetchone()
    if row is None or stage not in STAGES:
        return False
    current = row['stage']
    if actor.startswith(('system', 'crm')) and stage in FORWARD and current in FORWARD and FORWARD.index(stage) <= FORWARD.index(current):
        return False
    db.execute('UPDATE customers SET stage=?, updated=? WHERE id=?', (stage, now(), customer_id))
    audit(executor, db, actor, 'controller', customer_id, 'customer stage', stage, reason)
    return True


def set_stage(executor, actor, request):
    stage = text(request, 'stage', 20)
    reason = text(request, 'reason', 200, required=True)
    with executor.store.connection(write=True) as db:
        if not advance(db, executor, text(request, 'customer', 16), stage, actor, reason):
            raise ControlError('Choose a valid stage for an existing customer')
    return stage


# Demos -----------------------------------------------------------------------

def in_maintenance(executor, server):
    import infrastructure
    return infrastructure.in_maintenance(executor, server)


def capable(executor, server, project):
    if in_maintenance(executor, server):
        raise ControlError('The server is in maintenance. Take it out of maintenance to deploy to it.')
    capabilities = executor.fleet.capabilities(server)
    rows = [row for row in executor.fleet.servers() if row['host'] == server]
    if not rows or rows[0]['presence'] != 'online':
        raise ControlError('The server must be online')
    if not capabilities.get('packages') or 'provision' not in capabilities.get('actions', []):
        raise ControlError('This server has not enabled packaged instances')
    if not any(project.startswith(prefix) for prefix in capabilities.get('prefixes', [])):
        raise ControlError('This server does not accept that project name')
    if capabilities.get('projects', 0) >= capabilities.get('max_projects', 0):
        raise ControlError('This server has reached its packaged project limit')


def choose_server(executor, preferred=''):
    """The configured demo host, else the online packaged host with the most free memory."""
    candidates = []
    for row in executor.fleet.servers():
        capabilities = executor.fleet.capabilities(row['host'])
        if row['presence'] != 'online' or not capabilities.get('packages') or not capabilities.get('proxy') \
                or in_maintenance(executor, row['host']):
            continue
        snapshot = executor.fleet.snapshot(row['host'])[0] or {}
        resources = snapshot.get('resources', {})
        free = (resources.get('memory_total') or 0) - (resources.get('memory_used') or 0)
        candidates.append((row['host'] == preferred, free, row['host']))
    if not candidates:
        raise ControlError('No online server can host demos yet. Onboard a server with packaged instances enabled.')
    return max(candidates)[2]


def hostnames_for(manifest, slug, domain):
    primary = manifest['public']['primary']
    return {role: f'{slug}.{domain}' if role == primary else f'{slug}-{role}.{domain}' for role in manifest['public']['roles']}


def seal_for(public_key, value, job, purpose):
    return base64.b64encode(vault.seal_bytes(json.dumps(value).encode(), [public_key], {'job': job, 'purpose': purpose})).decode()


def box_key(executor, server):
    with executor.store.connection() as db:
        row = db.execute('SELECT box_key FROM servers WHERE host=?', (server,)).fetchone()
    if row is None or not row['box_key']:
        raise ControlError('The server is not enrolled')
    return row['box_key']


def stash(db, instance_id, purpose, value, actor, controller_box):
    """Keep a copy only the controller can open, for an audited reveal within 24 hours."""
    db.execute('INSERT INTO reveals VALUES (?,?,?,?,?,?,?,0)',
               (secrets.token_hex(16), instance_id, purpose,
                base64.b64encode(vault.seal_bytes(json.dumps(value).encode(), [controller_box], {'reveal': purpose})).decode(),
                actor, now(), now() + REVEAL_LIFETIME))


def create_demo(executor, actor, request):
    customer_id = text(request, 'customer', 16)
    if customer_id:
        record = customer(executor, customer_id)
    else:
        # A new customer is only created once everything else has been validated, so a retry never duplicates it.
        record = {'company': text(request, 'company', 80, required=True), 'email': text(request, 'email', 120)}
        if record['email'] and not EMAIL.fullmatch(record['email']):
            raise ControlError('Enter a valid contact email')
    name, version = text(request, 'template', 40, required=True), text(request, 'version', 40)
    if package.REPOSITORY_PACKAGE.fullmatch(name):
        raise ControlError('Use the GitHub repository wizard for this package')
    manifest = template(executor, name, version)
    slug = package.slugify(text(request, 'slug', 30) or record['company'])
    project = f'demo-{slug}'
    server = text(request, 'server', 63) or choose_server(executor, setting(executor, 'demo_server'))
    capable(executor, server, project)
    domain = setting(executor, 'demo_domain')
    branding = {key: text(request, f'branding.{key}', 200) for key in manifest['branding']}
    branding = {key: value for key, value in branding.items() if value}
    if 'company' in manifest['branding'] and not branding.get('company'):
        branding['company'] = record['company']
    modules = [key for key in manifest['modules'] if request.get(f'module.{key}') in ('on', 'true', True)]
    days = int(text(request, 'days', 3) or setting(executor, 'demo_days'))
    if not 1 <= days <= 90:
        raise ControlError('Demo length must be 1 to 90 days')
    instance = package.check_instance(manifest, {'profile': 'demo', 'project': project, 'branding': branding,
                                                 'modules': modules, 'hostnames': hostnames_for(manifest, slug, domain)})
    login_email = text(request, 'login_email', 120) or f'demo@{slug}.example'
    if not EMAIL.fullmatch(login_email):
        raise ControlError('Enter a valid demo login email')
    login = {'email': login_email, 'password': secrets.token_urlsafe(18), 'gate_user': slug[:24]}
    gate = request.get('gate', 'on') in ('on', 'true', True)
    sample = request.get('sample_data', 'on') in ('on', 'true', True)
    with executor.store.connection() as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (server, project)).fetchone():
            raise ControlError(f'{project} already exists on {server}. Choose another short name.')
    if not customer_id:
        customer_id = create_customer(executor, actor, request)
    instance_id = secrets.token_hex(8)
    job = secrets.token_hex(16)
    sealed = seal_for(box_key(executor, server), login, job, 'login')
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (server, project)).fetchone():
            raise ControlError(f'{project} already exists on {server}. Choose another short name.')
        db.execute("INSERT INTO instances VALUES (?,?,?,?,'demo',?,?,'provisioning',?,?,?,?,?,?,'')",
                   (instance_id, customer_id, server, project, manifest['name'], manifest['version'],
                    json.dumps(instance['hostnames']),
                    json.dumps({'branding': branding, 'modules': modules, 'gate': gate, 'sample_data': sample,
                                'login_email': login_email, 'gate_user': login['gate_user']}),
                    now() + days * 86400, now(), now(), job))
        stash(db, instance_id, 'demo login', {**login, 'url': 'https://' + instance['hostnames'][manifest['public']['primary']]},
              actor, executor.fleet.identity.box_public)
        advance(db, executor, customer_id, 'demo', 'system:demo', 'Demo provisioned')
        args = {'manifest': manifest, 'instance': instance, 'login': sealed, 'gate': gate, 'sample_data': sample}
        db.execute('INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server, args) '
                   "VALUES (?,?,?,'provision','queued',?,?,?,?,?)",
                   (job, actor, project, now(), now(), f'Demo for {record["company"]}', server, json.dumps(args)))
        executor.store.record(db, {'id': job, 'actor': actor, 'server': server, 'project': project, 'action': 'provision'},
                              'queued', f'{manifest["title"]} demo for {record["company"]}')
    return {'instance': instance_id, 'job': job, 'project': project, 'server': server, 'hostnames': instance['hostnames'],
            'customer': customer_id}


def provisioned(db, job, status, result):
    state = ('staged' if (result or {}).get('activation') == 'staged' else 'active') if status == 'succeeded' else 'failed'
    detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
    db.execute("UPDATE instances SET status=?, updated=?, detail=? WHERE job=? AND status='provisioning'",
               (state, now(), detail, job['id']))


def reveal(executor, actor, request):
    """Show generated credentials to an operator. Every reveal is journaled; copies expire after 24 hours."""
    instance_id = text(request, 'instance', 16)
    with executor.store.connection(write=True) as db:
        db.execute('DELETE FROM reveals WHERE expires < ?', (now(),))
        row = db.execute('SELECT * FROM reveals WHERE instance=? ORDER BY created DESC LIMIT 1', (instance_id,)).fetchone()
        if row is None:
            raise ControlError('Credentials are only kept for 24 hours. Rotate the login to issue new ones.')
        plain, _ = vault.open_bytes(base64.b64decode(row['sealed']), executor.fleet.identity.box, context={'reveal': row['purpose']})
        db.execute('UPDATE reveals SET revealed=revealed+1 WHERE id=?', (row['id'],))
        instance = db.execute('SELECT server, project FROM instances WHERE id=?', (instance_id,)).fetchone()
        audit(executor, db, actor, instance['server'], instance['project'], 'credentials', 'revealed', row['purpose'])
    return {'purpose': row['purpose'], 'expires': row['expires'], **json.loads(plain)}


def instance_row(executor, instance_id):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM instances WHERE id=?', (instance_id,)).fetchone()
    if row is None:
        raise ControlError('Instance not found')
    data = dict(row)
    data['hostnames'], data['spec'] = json.loads(data['hostnames']), json.loads(data['spec'])
    return data


def instance_job(executor, actor, instance_id, action, args, detail, states, job=None):
    row = instance_row(executor, instance_id)
    if row['status'] not in states:
        raise ControlError(f'This {row["kind"]} is {row["status"]}')
    executor.permitted(row['project'], action, row['server'])
    job = executor.store.enqueue(actor, row['server'], row['project'], action, args(job) if callable(args) else args, detail, job)
    if job is None:
        raise ControlError('Another job is active for this instance')
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE instances SET job=?, updated=? WHERE id=?', (job, now(), instance_id))
    return {'job': job, 'instance': instance_id}


def rotate_login(executor, actor, request):
    """Issue a new demo password: the app login is recreated and the access gate re-hashed."""
    row = instance_row(executor, text(request, 'instance', 16))
    login = {'email': row['spec'].get('login_email', ''), 'password': secrets.token_urlsafe(18),
             'gate_user': row['spec'].get('gate_user', 'demo')}
    job = secrets.token_hex(16)
    sealed = seal_for(box_key(executor, row['server']), login, job, 'login')
    result = instance_job(executor, actor, row['id'], 'route', {'rotate': True, 'login': sealed},
                          'Rotated the demo login', ('active',), job)
    with executor.store.connection(write=True) as db:
        stash(db, row['id'], 'demo login', {**login, 'url': 'https://' + next(iter(row['hostnames'].values()), '')},
              actor, executor.fleet.identity.box_public)
    return result


def suspend_demo(executor, actor, request):
    return instance_job(executor, actor, text(request, 'instance', 16), 'suspend', {}, 'Paused by an operator', ('active',))


def resume_demo(executor, actor, request):
    row = instance_row(executor, text(request, 'instance', 16))
    if row['kind'] == 'demo' and row['expires_at'] < now():
        raise ControlError('Extend the demo before resuming it')
    return instance_job(executor, actor, row['id'], 'resume', {}, 'Resumed by an operator', ('suspended',))


def extend_demo(executor, actor, request):
    row = instance_row(executor, text(request, 'instance', 16))
    days = int(text(request, 'days', 3) or 7)
    if row['kind'] != 'demo' or not 1 <= days <= 60:
        raise ControlError('Demos can be extended by 1 to 60 days')
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE instances SET expires_at=?, updated=? WHERE id=?', (max(row['expires_at'], now()) + days * 86400, now(), row['id']))
        audit(executor, db, actor, row['server'], row['project'], 'demo', 'extended', f'{days} days')
    return row['id']


def instance_finished(state_on_success):
    def hook(db, job, status, result):
        if status == 'succeeded':
            db.execute("UPDATE instances SET status=?, updated=? WHERE server=? AND project=? AND status NOT IN ('retired', 'deleted')",
                       (state_on_success, now(), job['server'], job['project']))
    return hook


def setting_recovery(executor):
    with executor.store.connection() as db:
        row = db.execute("SELECT value FROM settings WHERE key='recovery.public_key'").fetchone()
    return json.loads(row[0]) if row else ''


def save_recovery(executor, actor, request):
    """Offline recovery recipient added to every transfer and backup. The private key never touches Deploy."""
    import protocol
    value = text(request, 'public_key', 60)
    if value:
        protocol.unb64(value, 32)
    with executor.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('recovery.public_key', ?)", (json.dumps(value),))
        audit(executor, db, actor, 'controller', 'recovery key', 'setting', 'updated',
              protocol.fingerprint(value) if value else 'removed')
    return bool(value)


def expiry_tick(executor):
    """Suspend demos at expiry. The agent stops services and serves a paused notice; data is kept."""
    with executor.store.connection() as db:
        due = [dict(row) for row in db.execute("SELECT * FROM instances WHERE kind='demo' AND status='active' AND expires_at < ?",
                                               (now(),))]
    for row in due:
        job = executor.store.enqueue('system:expiry', row['server'], row['project'], 'suspend', {}, 'Demo expired')
        if job:
            with executor.store.connection(write=True) as db:
                db.execute('UPDATE instances SET job=?, updated=? WHERE id=?', (job, now(), row['id']))


# Vlyntro CRM events ---------------------------------------------------------

def crm_secret(executor):
    return executor.crm_secret if getattr(executor, 'crm_secret', '') else ''


def crm_event(executor, _actor, message):
    """Verify a signed event from Vlyntro CRM (Stripe-style ``t=<unix>,v1=<hex>`` over ``t.body``)."""
    secret = crm_secret(executor)
    if not secret:
        raise ControlError('CRM integration is not configured')
    raw = base64.b64decode(message.get('raw', ''), validate=True)
    parts = dict(item.split('=', 1) for item in str(message.get('signature', '')).split(',') if '=' in item)
    if not parts.get('t', '').isdigit() or abs(now() - int(parts['t'])) > EVENT_TOLERANCE:
        raise ControlError('Rejected')
    expected = hmac.new(secret.encode(), parts['t'].encode() + b'.' + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts.get('v1', '')):
        raise ControlError('Rejected')
    event = json.loads(raw)
    event_id, kind = str(event.get('id', ''))[:64], str(event.get('type', ''))[:40]
    reference = str((event.get('customer') or {}).get('ref', ''))[:64]
    email = str((event.get('customer') or {}).get('email', ''))[:120].casefold()
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', event_id):
        raise ControlError('Event id is required')
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM crm_events WHERE id=?', (event_id,)).fetchone():
            return {'duplicate': True}
        row = None
        if reference:
            row = db.execute('SELECT id FROM customers WHERE crm_ref=?', (reference,)).fetchone()
        if row is None and email:
            row = db.execute('SELECT id FROM customers WHERE lower(email)=?', (email,)).fetchone()
        status = 'unmatched'
        if row is not None and kind in EVENT_STAGES:
            status = 'applied' if advance(db, executor, row['id'], EVENT_STAGES[kind], 'crm:' + kind, f'Vlyntro CRM {kind}') else 'ignored'
        db.execute('INSERT INTO crm_events VALUES (?,?,?,?,?,?)',
                   (event_id, now(), kind, row['id'] if row else '', json.dumps({'ref': reference, 'amount': event.get('amount')})[:500], status))
    return {'status': status}


# Views ----------------------------------------------------------------------

def customers_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        customers = [dict(row) for row in db.execute('SELECT * FROM customers ORDER BY updated DESC LIMIT 200')]
        instances = [dict(row) for row in db.execute('SELECT * FROM instances ORDER BY created DESC LIMIT 400')]
        events = [dict(row) for row in db.execute('SELECT * FROM crm_events ORDER BY received DESC LIMIT 20')]
        promotions = [dict(row) for row in db.execute('SELECT id, customer, status, updated FROM promotions ORDER BY updated DESC')]
    servers = {row['host']: row for row in executor.fleet.servers()}
    for row in instances:
        row['hostnames'], row['spec'] = json.loads(row['hostnames']), json.loads(row['spec'])
        row['server_presence'] = servers.get(row['server'], {}).get('presence', 'unknown')
    for item in customers:
        item['instances'] = [row for row in instances if row['customer'] == item['id']]
        item['promotion'] = next((row for row in promotions if row['customer'] == item['id']), None)
        if not operator:
            item['notes'] = ''
    return {'customers': customers, 'events': events if operator else [], 'templates': templates(executor),
            'stages': STAGES, 'settings': {key: setting(executor, key) for key in DEFAULTS},
            'hosts': [{'host': row['host'], 'label': row['label'], 'presence': row['presence'],
                       'capabilities': executor.fleet.capabilities(row['host'])} for row in servers.values()]}


def customer_view(executor, actor, operator, request):
    data = customer(executor, text(request, 'customer', 16))
    view = customers_view(executor, actor, operator, request)
    item = next(row for row in view['customers'] if row['id'] == data['id'])
    with executor.store.connection() as db:
        history = [dict(row) for row in db.execute(
            "SELECT at, actor, action, event, detail FROM journal WHERE project=? OR project IN "
            "(SELECT project FROM instances WHERE customer=?) ORDER BY seq DESC LIMIT 40", (data['id'], data['id']))]
    if not operator:
        for row in history:
            row.pop('actor')
    return {**view, 'customer': item, 'history': history}


def save_setting(executor, actor, request):
    key = text(request, 'key', 40)
    if key not in DEFAULTS:
        raise ControlError('Unknown setting')
    raw = text(request, 'value', 200)
    if key == 'demo_domain' and not package.HOSTNAME.fullmatch(raw):
        raise ControlError('Enter a domain such as demo.vlyntro.com')
    value = int(raw) if isinstance(DEFAULTS[key], int) else raw
    if isinstance(value, int) and not 1 <= value <= 365:
        raise ControlError('Enter 1 to 365 days')
    with executor.store.connection(write=True) as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('lifecycle.' + key, json.dumps(value)))
        audit(executor, db, actor, 'controller', key, 'setting', 'updated', str(value))
    return value


def install(executor, state_dir):
    executor.views.update({'customers': customers_view, 'customer': customer_view})
    executor.operator_routes.update({
        'template-register': register_template, 'customer-create': create_customer, 'customer-stage': set_stage,
        'demo-create': create_demo, 'reveal': reveal, 'demo-extend': extend_demo, 'demo-suspend': suspend_demo,
        'demo-resume': resume_demo, 'login-rotate': rotate_login, 'lifecycle-setting': save_setting,
        'recovery-key': save_recovery,
        'external:crm-event': crm_event})
    executor.job_actions['provision'] = {'capability': capable, 'timeout': 1800}
    executor.job_actions['route'] = {'timeout': 600}
    for action in ('suspend', 'resume', 'job', 'go-live', 'transfer-out', 'transfer-in', 'dns-check'):
        executor.job_actions.setdefault(action, {'timeout': 1800})
    # The operator's typed confirmation at the controller becomes the agent's own DELETE confirmation.
    executor.job_actions['teardown'] = {'timeout': 1800, 'build': lambda _, db, row, args: {**args, 'confirm': f'DELETE {row["project"]}'}}
    executor.fleet.completions['provision'] = provisioned
    executor.fleet.completions['suspend'] = instance_finished('suspended')
    executor.fleet.completions['resume'] = instance_finished('active')
    executor.ticks.append(expiry_tick)
    secret_file = state_dir / 'crm-webhook-secret'
    executor.crm_secret = secret_file.read_text().strip() if secret_file.exists() else ''
