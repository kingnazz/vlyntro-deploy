"""Phase 5 controller module: provider connections, their catalog, and purchases under spending approval.

Provider tokens are sealed to the controller (and the offline recovery key) and opened only inside the
controller process to make a request. No view returns a token; the dashboard and the browser never hold one.
Catalog and discovery data are fetched by an explicit operator refresh and cached, so rendering a page never
calls a provider.
"""
import base64
import json
import os
import re
import secrets
import time
from decimal import Decimal, InvalidOperation

import fleet as fleet_module
import onboarding
import providers
import runtime
import vault
from control import ControlError

LABEL = re.compile(r'[^\x00-\x1f<>]{1,60}')
TOKEN = re.compile(r'[A-Za-z0-9_.:-]{16,200}')
MAX_CONNECTIONS = 20


def now():
    return int(time.time())


def text(request, key, limit=200, required=False):
    value = request.get(key)
    value = value.strip() if isinstance(value, str) else ''
    if required and not value:
        raise ControlError(f'{key.replace("_", " ").capitalize()} is required')
    return value[:limit]


def audit(executor, db, actor, project, action, event, detail=''):
    executor.store.record(db, {'id': secrets.token_hex(8), 'actor': actor, 'server': 'controller', 'project': project,
                               'action': action}, event, detail)


# Credentials -------------------------------------------------------------------

def _recipients(executor):
    import backups
    return backups.recipients(executor)


def seal_token(executor, connection_id, token):
    blob = vault.seal_bytes(json.dumps({'token': token}).encode(), _recipients(executor), {'provider': connection_id})
    return base64.b64encode(blob).decode()


def open_token(executor, row):
    plain, _ = vault.open_bytes(base64.b64decode(row['secret']), executor.fleet.identity.box, context={'provider': row['id']})
    return json.loads(plain)['token']


def transport_for(executor, provider):
    """Tests and the preview install mocks here; production uses the real HTTPS transport."""
    factory = getattr(executor, 'provider_transport', None)
    return factory(provider) if factory else None


def connection(executor, connection_id):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM provider_connections WHERE id=?', (connection_id,)).fetchone()
    if row is None:
        raise ControlError('Provider connection not found')
    return dict(row)


def client(executor, row):
    return providers.adapter(row['provider'], open_token(executor, row), transport_for(executor, row['provider']))


def public(row):
    """A connection as views may show it: never the secret."""
    catalog = json.loads(row.get('catalog') or '{}')
    supports = sorted(providers.ADAPTERS[row['provider']].supports) if row['provider'] in providers.ADAPTERS else []
    return {'id': row['id'], 'provider': row['provider'], 'title': providers.TITLES.get(row['provider'], row['provider']),
            'label': row['label'], 'status': row['status'], 'checked': row['checked'], 'detail': row['detail'],
            'catalog_at': row['catalog_at'], 'supports': supports, 'catalog': catalog,
            'discovered': json.loads(row.get('discovered') or '[]')}


# Operator routes -------------------------------------------------------------------

def connect(executor, actor, request):
    provider = text(request, 'provider', 20, True)
    if provider not in providers.ADAPTERS:
        raise ControlError('Choose Hetzner Cloud, DigitalOcean or SSD Nodes. Other providers use manual registration.')
    label = text(request, 'label', 60) or providers.TITLES[provider]
    token = request.get('token') if isinstance(request.get('token'), str) else ''
    token = token.strip()
    if not LABEL.fullmatch(label):
        raise ControlError('Use a plain name for the connection')
    if not TOKEN.fullmatch(token):
        raise ControlError('Paste the API token exactly as the provider shows it')
    adapter = providers.adapter(provider, token, transport_for(executor, provider))
    try:
        adapter.check()
    except providers.ProviderError as error:
        raise ControlError(f'{error} The connection was not saved.') from error
    connection_id = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT count(*) FROM provider_connections').fetchone()[0] >= MAX_CONNECTIONS:
            raise ControlError('Too many provider connections')
        db.execute("INSERT INTO provider_connections (id, provider, label, secret, status, checked, detail, actor, created) "
                   "VALUES (?,?,?,?,'connected',?,'Token accepted',?,?)",
                   (connection_id, provider, label, seal_token(executor, connection_id, token), now(), actor, now()))
        audit(executor, db, actor, connection_id, 'provider connection', 'connected', f'{providers.TITLES[provider]} · {label}')
    refresh(executor, actor, {'connection': connection_id})
    return {'connection': connection_id}


def refresh(executor, actor, request):
    """Fetch regions, plans and images (or, for SSD Nodes, the existing servers) and cache them."""
    row = connection(executor, text(request, 'connection', 16, True))
    adapter = client(executor, row)
    catalog, discovered, status, detail = json.loads(row['catalog'] or '{}'), json.loads(row['discovered'] or '[]'), 'connected', ''
    try:
        if 'catalog' in adapter.supports:
            catalog = adapter.catalog()
        discovered = adapter.servers()[:200]
        detail = f'{len(discovered)} servers found'
    except providers.ProviderError as error:
        status, detail = ('rejected' if error.status in (401, 403) else 'unreachable'), str(error)
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE provider_connections SET catalog=?, catalog_at=?, discovered=?, status=?, checked=?, detail=? WHERE id=?',
                   (json.dumps(catalog), now() if status == 'connected' else row['catalog_at'], json.dumps(discovered),
                    status, now(), detail[:300], row['id']))
        audit(executor, db, actor, row['id'], 'provider connection', 'refreshed' if status == 'connected' else status, detail[:200])
    if status != 'connected':
        raise ControlError(detail)
    return {'connection': row['id'], 'servers': len(discovered)}


def disconnect(executor, actor, request):
    row = connection(executor, text(request, 'connection', 16, True))
    if str(request.get('confirmation', '')).strip() != f'DISCONNECT {row["label"]}':
        raise ControlError(f'Type DISCONNECT {row["label"]} to remove the stored token')
    with executor.store.connection(write=True) as db:
        if db.execute("SELECT 1 FROM provisions WHERE connection=? AND status NOT IN ('failed', 'cancelled', 'ready')",
                      (row['id'],)).fetchone():
            raise ControlError('Finish or cancel this connection’s purchases first')
        db.execute('DELETE FROM provider_connections WHERE id=?', (row['id'],))
        db.execute("UPDATE server_profiles SET connection='', remote_id='' WHERE connection=?", (row['id'],))
        audit(executor, db, actor, row['id'], 'provider connection', 'disconnected', row['label'])
    return {'connection': row['id']}


# Views ---------------------------------------------------------------------------

def providers_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [public(dict(row)) for row in db.execute('SELECT * FROM provider_connections ORDER BY created')]
    if not operator:
        for row in rows:
            row['discovered'] = [{key: item.get(key) for key in ('name', 'status')} for item in row['discovered']]
    return {'connections': rows, 'providers': [{'key': key, 'title': adapter.title, 'supports': sorted(adapter.supports)}
                                               for key, adapter in providers.ADAPTERS.items()]}




# Spending ----------------------------------------------------------------------------
#
# A purchase needs, in order: purchasing enabled in the console AND PROVIDER_PURCHASES=enabled in the controller's
# environment; a quote priced from the cached catalog within the per-server and monthly limits; an approval that
# types the amount; and the job re-checking all of it when it runs. Development, CI and the preview never set the
# environment variable, so they cannot buy anything whatever the console says.

COMMITTED = ('approved', 'creating', 'uncertain', 'created')
OPEN = ('awaiting approval', 'approved', 'creating', 'uncertain')
ENVIRONMENTS = {'production': 'production', 'demo': 'staging', 'development': 'development'}
CLASSES = {'production': 'production', 'demo': 'demo', 'development': 'development'}


def amount(value, label='Amount'):
    try:
        parsed = Decimal(str(value).strip() or '0')
    except InvalidOperation as error:
        raise ControlError(f'{label} must be a number such as 25.00') from error
    if not parsed.is_finite() or parsed < 0 or parsed > 100000:
        raise ControlError(f'{label} must be between 0 and 100000')
    return parsed.quantize(Decimal('0.01'))


def spending(executor):
    with executor.store.connection() as db:
        row = db.execute("SELECT value FROM settings WHERE key='spending'").fetchone()
    saved = json.loads(row[0]) if row else {}
    return {'purchasing': 'disabled', 'monthly_limit': '0.00', 'server_limit': '0.00', **saved,
            'environment_allows': os.environ.get('PROVIDER_PURCHASES') == 'enabled'}


def save_spending(executor, actor, request):
    current = {key: value for key, value in spending(executor).items() if key != 'environment_allows'}
    update = {}
    for key, label in (('monthly_limit', 'Monthly limit'), ('server_limit', 'Per-server limit')):
        if text(request, key, 20):
            update[key] = str(amount(text(request, key, 20), label))
    purchasing = text(request, 'purchasing', 10)
    if purchasing:
        if purchasing not in ('enabled', 'disabled'):
            raise ControlError('Purchasing is enabled or disabled')
        if purchasing == 'enabled' and current['purchasing'] != 'enabled' \
                and str(request.get('confirmation', '')).strip() != 'ENABLE PURCHASES':
            raise ControlError('Type ENABLE PURCHASES to allow Deploy to buy servers within these limits')
        update['purchasing'] = purchasing
    if not update:
        raise ControlError('Nothing to update')
    with executor.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('spending', ?)", (json.dumps({**current, **update}),))
        audit(executor, db, actor, 'spending', 'spending', 'updated', ', '.join(f'{key}={value}' for key, value in sorted(update.items())))
    return sorted(update)


def committed(db, currency, exclude=''):
    """Monthly spend already approved or bought through Deploy, in one currency."""
    rows = db.execute(f'SELECT price FROM provisions WHERE currency=? AND id!=? AND status IN {COMMITTED!r}'.replace(',)', ')'),
                      (currency, exclude)).fetchall()
    return sum((Decimal(row[0]) for row in rows), Decimal('0.00'))


def within_budget(executor, db, price, currency, exclude=''):
    """Raise unless a plan at ``price`` per month fits every limit. Limits apply per currency."""
    limits = spending(executor)
    server_limit, monthly_limit = Decimal(limits['server_limit']), Decimal(limits['monthly_limit'])
    if monthly_limit <= 0 or server_limit <= 0:
        raise ControlError('Set a monthly limit and a per-server limit under Settings before buying servers')
    if price > server_limit:
        raise ControlError(f'{price} {currency} a month is above the per-server limit of {server_limit}')
    total = committed(db, currency, exclude) + price
    if total > monthly_limit:
        raise ControlError(f'This would bring committed spend to {total} {currency} a month, above the limit of {monthly_limit}')
    return total


def purchasing_allowed(executor):
    limits = spending(executor)
    if limits['purchasing'] != 'enabled':
        raise ControlError('Purchasing is turned off under Settings')
    if not limits['environment_allows']:
        raise ControlError('Purchasing is not enabled on this controller (PROVIDER_PURCHASES). Nothing was bought.')


def phrase(row):
    return f'APPROVE {row["price"]} {row["currency"]}/MONTH {row["host"]}'


def provision(executor, provision_id):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM provisions WHERE id=?', (provision_id,)).fetchone()
    if row is None:
        raise ControlError('Purchase not found')
    return dict(row)


def priced(row_connection, region, plan, image):
    catalog = json.loads(row_connection['catalog'] or '{}')
    found = next((item for item in catalog.get('plans', []) if item['id'] == plan), None)
    if not catalog or found is None or region not in found.get('prices', {}):
        raise ControlError('That plan is not offered in that region. Refresh the provider catalog and choose again.')
    if not any(item['id'] == image for item in catalog.get('images', [])):
        raise ControlError('Choose one of the listed Ubuntu images')
    if not any(item['id'] == region for item in catalog.get('regions', [])):
        raise ControlError('Choose one of the listed regions')
    return Decimal(found['prices'][region]), catalog.get('currency', 'USD')


def quote(executor, actor, request):
    row = connection(executor, text(request, 'connection', 16, True))
    adapter_class = providers.ADAPTERS[row['provider']]
    if 'create' not in adapter_class.supports:
        raise ControlError(f'{adapter_class.title} cannot create servers through its API. Order it in their console '
                           'and register it as an existing server.')
    host = fleet_module.text(request.get('host'), 63, fleet_module.SERVER_ID, label='Server ID')
    label = text(request, 'label', 60) or host
    environment = text(request, 'environment', 20)
    if environment not in ENVIRONMENTS:
        raise ControlError('Choose production, demo or development')
    customer = text(request, 'customer', 16)
    region, plan, image = (text(request, key, 60, True) for key in ('region', 'plan', 'image'))
    price, currency = priced(row, region, plan, image)
    registered = next((item for item in executor.fleet.servers() if item['host'] == host), None)
    if registered:
        with executor.store.connection() as db:
            retry = db.execute("SELECT 1 FROM provisions WHERE host=? AND status IN ('failed', 'cancelled')", (host,)).fetchone()
        # Only the pending registration left by an earlier purchase that bought nothing can be reused.
        if not retry or registered['status'] == 'enrolled':
            raise ControlError(f'{host} is already registered. Choose another server ID.')
    if any(item.get('name') == host for item in json.loads(row['discovered'] or '[]')):
        raise ControlError(f'A server named {host} already exists in this provider account. Register it instead of buying another.')
    provision_id = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        if customer and not db.execute('SELECT 1 FROM customers WHERE id=?', (customer,)).fetchone():
            raise ControlError('Customer not found')
        within_budget(executor, db, price, currency)
        try:
            db.execute("INSERT INTO provisions (id, connection, provider, host, name, label, region, plan, image, price, currency, "
                       "environment, customer, status, actor, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'awaiting approval',?,?,?)",
                       (provision_id, row['id'], row['provider'], host, host, label, region, plan, image, str(price), currency,
                        environment, customer, actor, now(), now()))
        except Exception as error:  # sqlite3.IntegrityError: one intent per server ID and per name.
            raise ControlError(f'A purchase for {host} already exists') from error
        audit(executor, db, actor, host, 'purchase', 'quoted', f'{adapter_class.title} {plan} in {region}: {price} {currency}/month')
    return {'provision': provision_id, 'phrase': phrase({'price': str(price), 'currency': currency, 'host': host})}


def approve(executor, actor, request):
    row = provision(executor, text(request, 'provision', 16, True))
    if row['status'] != 'awaiting approval':
        raise ControlError(f'This purchase is {row["status"]}')
    if str(request.get('confirmation', '')).strip() != phrase(row):
        raise ControlError(f'Type {phrase(row)} to approve this spend')
    purchasing_allowed(executor)
    price, currency = priced(connection(executor, row['connection']), row['region'], row['plan'], row['image'])
    if str(price) != row['price'] or currency != row['currency']:
        raise ControlError(f'The price changed to {price} {currency}. Cancel this purchase and quote again.')
    with executor.store.connection(write=True) as db:
        within_budget(executor, db, price, currency, exclude=row['id'])
        if db.execute("UPDATE provisions SET status='approved', approved_by=?, approved_at=?, updated=? "
                      "WHERE id=? AND status='awaiting approval'", (actor, now(), now(), row['id'])).rowcount != 1:
            raise ControlError('This purchase changed while you were approving it')
        audit(executor, db, actor, row['host'], 'purchase', 'spend approved', phrase(row))
    job = executor.store.enqueue(actor, 'controller', row['host'], 'purchase', {'provision': row['id']},
                                 f'Buy {row["plan"]} for {row["price"]} {row["currency"]}/month')
    if job is None:
        raise ControlError('A job is already active for this server')
    return {'job': job}


def cancel(executor, actor, request):
    row = provision(executor, text(request, 'provision', 16, True))
    with executor.store.connection(write=True) as db:
        if db.execute("UPDATE provisions SET status='cancelled', updated=? WHERE id=? AND status IN ('awaiting approval', 'approved')",
                      (now(), row['id'])).rowcount != 1:
            raise ControlError('Only a purchase that has not started can be cancelled')
        db.execute("UPDATE jobs SET status='cancelled', updated=?, detail='Purchase cancelled' "
                   "WHERE server='controller' AND project=? AND action='purchase' AND status='queued'", (now(), row['host']))
        audit(executor, db, actor, row['host'], 'purchase', 'cancelled')
    return {'provision': row['id']}


def host_key(executor, row):
    """The server's future host key: generated once, sealed, reused on every attempt and adoption."""
    if row['host_key']:
        return json.loads(row['host_key'])
    private, public = onboarding.keypair(row['host'])
    public = ' '.join(public.split()[:2])
    sealed = base64.b64encode(vault.seal_bytes(private.encode(), [executor.fleet.identity.box_public],
                                               {'host-key': row['id']})).decode()
    value = {'public': public, 'sealed': sealed}
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE provisions SET host_key=?, updated=? WHERE id=?', (json.dumps(value), now(), row['id']))
    return value


def prepare(executor, row, actor):
    """Everything the purchase needs before money is spent, idempotently: registry entry, bootstrap key, host key."""
    if not any(item['host'] == row['host'] for item in executor.fleet.servers()):
        executor.fleet.register(actor, {'host': row['host'], 'label': row['label'], 'environment': ENVIRONMENTS[row['environment']],
                                        'provider': providers.TITLES[row['provider']], 'location': row['region'],
                                        'purpose': f'{row["plan"]} bought through Deploy'})
    with executor.store.connection() as db:
        record = db.execute('SELECT private_key, status FROM onboarding WHERE server=?', (row['host'],)).fetchone()
    if record is None or not record['private_key']:
        onboarding.begin(executor, actor, {'server': row['host']})
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE onboarding SET method='provider' WHERE server=?", (row['host'],))
    key = host_key(executor, row)
    with executor.store.connection() as db:
        public = db.execute('SELECT public_key FROM onboarding WHERE server=?', (row['host'],)).fetchone()[0]
    return key, public


def set_status(executor, row, status, detail, actor, event=None):
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE provisions SET status=?, detail=?, updated=? WHERE id=?', (status, detail[:300], now(), row['id']))
        audit(executor, db, actor, row['host'], 'purchase', event or status, detail[:300])


def adopt(executor, row, server, actor, adapter):
    """Record a server the provider created for this intent: address, pinned host key, profile. Never buys."""
    attempts, delay = getattr(executor, 'provider_poll', (30, 10))
    for _ in range(attempts):
        if server.get('address'):
            break
        time.sleep(delay)
        server = adapter.server(server['id'])
    key = json.loads(provision(executor, row['id'])['host_key'])
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE provisions SET remote_id=?, address=?, status='created', detail=?, updated=? WHERE id=?",
                   (server['id'], server.get('address', ''), 'Created' if server.get('address') else 'Created; waiting for its address',
                    now(), row['id']))
        db.execute("INSERT INTO server_profiles (host, owner, customer, class, monthly_cost, currency, connection, remote_id, updated) "
                   "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(host) DO UPDATE SET connection=excluded.connection, "
                   "remote_id=excluded.remote_id, monthly_cost=excluded.monthly_cost, currency=excluded.currency, updated=excluded.updated",
                   (row['host'], 'customer' if row['customer'] else 'vlyntro', row['customer'], CLASSES[row['environment']],
                    row['price'], row['currency'], row['connection'], server['id'], now()))
        audit(executor, db, actor, row['host'], 'purchase', 'server created', f'{providers.TITLES[row["provider"]]} server {server["id"]}')
    if server.get('address'):
        executor.fleet.update(actor, {'host': row['host'], 'address': server['address']})
        line = f'{server["address"]} {key["public"]}'
        with executor.store.connection(write=True) as db:
            db.execute("UPDATE onboarding SET host_key=?, status='ready to bootstrap', updated=? WHERE server=? AND status IN "
                       "('awaiting server', 'confirm host key')",
                       (json.dumps({'line': line, 'fingerprint': onboarding.fingerprint(line), 'port': 22, 'source': 'cloud-init'}),
                        now(), row['host']))
            audit(executor, db, actor, row['host'], 'onboarding', 'host key pinned', onboarding.fingerprint(line) + ' (set before boot)')
    return server


def purchase_job(executor, job):
    """Controller job. The intent moves to 'creating' in a committed transaction before the provider is asked, so a
    lost answer or an interrupted worker can never lead to a second purchase."""
    row = provision(executor, json.loads(job['args'] or '{}').get('provision', ''))
    if row['host'] != job['project'] or row['status'] != 'approved':
        raise ControlError(f'This purchase is {row["status"]}; nothing was bought')
    purchasing_allowed(executor)
    price, currency = priced(connection(executor, row['connection']), row['region'], row['plan'], row['image'])
    with executor.store.connection() as db:
        within_budget(executor, db, price, currency, exclude=row['id'])
    if str(price) != row['price']:
        set_status(executor, row, 'failed', f'The price changed to {price} {currency} after approval. Nothing was bought.', job['actor'])
        raise ControlError('The price changed after approval; nothing was bought')
    key, bootstrap_key = prepare(executor, row, job['actor'])
    private, _ = vault.open_bytes(base64.b64decode(key['sealed']), executor.fleet.identity.box, context={'host-key': row['id']})
    with executor.store.connection(write=True) as db:
        if db.execute("UPDATE provisions SET status='creating', attempts=attempts+1, updated=? WHERE id=? AND status='approved'",
                      (now(), row['id'])).rowcount != 1:
            raise ControlError('This purchase is no longer approved')
        audit(executor, db, job['actor'], row['host'], 'purchase', 'creating', f'Asking {providers.TITLES[row["provider"]]}')
    adapter = client(executor, connection(executor, row['connection']))
    try:
        found = adapter.find(row['id'])
    except ControlError as error:
        set_status(executor, row, 'failed', f'Could not check for an existing server ({error}). Nothing was bought.', job['actor'])
        raise ControlError(f'{error}. Nothing was bought.') from error
    try:
        if found:
            server = found[0]
            set_status(executor, row, 'creating', 'Found a server for this purchase; adopting it', job['actor'], 'adopted')
        else:
            key_id = adapter.ensure_ssh_key(f'vlyntro-bootstrap-{row["host"]}', bootstrap_key)
            with executor.store.connection(write=True) as db:
                db.execute('UPDATE provisions SET ssh_key_id=? WHERE id=?', (key_id, row['id']))
            server = adapter.create(row['name'], row['region'], row['plan'], row['image'], key_id,
                                    providers.cloud_init(private.decode(), key['public']), row['id'])
    except providers.OutcomeUnknown as error:
        set_status(executor, row, 'uncertain', str(error), job['actor'])
        raise runtime.OutcomeUnknown(f'{error} Use Check with provider; Deploy will not buy again on its own.') from error
    except ControlError as error:
        set_status(executor, row, 'failed', f'{error}. Nothing was bought.', job['actor'])
        raise ControlError(f'{error}. Nothing was bought.') from error
    server = adopt(executor, row, server, job['actor'], adapter)
    return {'remote_id': server['id'], 'detail': f'{providers.TITLES[row["provider"]]} server {server["id"]} created for '
                                                f'{row["price"]} {row["currency"]}/month. Review the bootstrap on the server page.'}


def check_purchase(executor, server, project):
    if server != 'controller':
        raise ControlError('Purchases run on the controller')


def reconcile(executor, actor, request):
    """Resolve an uncertain or interrupted purchase by asking the provider for this intent's marker. Never buys."""
    row = provision(executor, text(request, 'provision', 16, True))
    if row['status'] not in ('uncertain', 'creating', 'created'):
        raise ControlError('Only an uncertain, interrupted or incomplete purchase needs checking')
    with executor.store.connection() as db:
        if db.execute("SELECT 1 FROM jobs WHERE server='controller' AND project=? AND action='purchase' "
                      "AND status IN ('queued', 'dispatched', 'running')", (row['host'],)).fetchone():
            raise ControlError('The purchase is still running')
    adapter = client(executor, connection(executor, row['connection']))
    if row['status'] == 'created' and row['remote_id']:
        server = adopt(executor, row, adapter.server(row['remote_id']), actor, adapter)
        return {'status': 'created', 'address': server.get('address', '')}
    found = adapter.find(row['id'])
    if not found:
        set_status(executor, row, 'failed', 'The provider has no server for this purchase. Nothing was bought; quote again to retry.', actor,
                   'checked: not created')
        return {'status': 'failed'}
    adopt(executor, row, found[0], actor, adapter)
    return {'status': 'created'}


def provisions_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM provisions ORDER BY created DESC LIMIT 100')]
        limits = spending(executor)
        totals = {}
        for row in rows:
            row.pop('host_key', None)
            row['phrase'] = phrase(row) if row['status'] == 'awaiting approval' and operator else ''
            if not operator:
                row['actor'] = row['approved_by'] = ''
        for currency in sorted({row['currency'] for row in rows}):
            totals[currency] = str(committed(db, currency))
    return {'provisions': rows, 'spending': limits, 'committed': totals}


def install(executor, state_dir):
    executor.views.update(providers=providers_view, provisions=provisions_view)
    executor.operator_routes.update({'provider-connect': connect, 'provider-refresh': refresh, 'provider-disconnect': disconnect,
                                     'spending-settings': save_spending, 'provision-quote': quote, 'provision-approve': approve,
                                     'provision-cancel': cancel, 'provision-check': reconcile})
    executor.job_actions['purchase'] = {'controller': purchase_job, 'check': check_purchase}
    original = executor.remote_actions

    def remote_actions(server, project):
        actions = original(server, project)
        return actions + ['purchase'] if server == 'controller' else actions
    executor.remote_actions = remote_actions
