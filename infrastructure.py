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
        if (not retry or registered['status'] == 'enrolled'
                or registered['attachment_mode'] != fleet_module.COMPOSE_ATTACHMENT):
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


# Fleet ownership, maintenance and power ----------------------------------------------

OWNERS = ('vlyntro', 'customer')
SERVER_CLASSES = ('production', 'demo', 'development', 'shared')
CURRENCY = re.compile(r'[A-Z]{3}')
DATE = re.compile(r'20[0-9]{2}-[01][0-9]-[0-3][0-9]')
# Actions that put new work on a server; none of them may target a server in maintenance.
DEPLOYING = ('provision', 'route', 'go-live', 'transfer-in', 'upgrade', 'resources', 'redeploy', 'release')
POWER_ACTIONS = {'reboot': 'reboot', 'power-off': 'power_off', 'power-on': 'power_on'}


def profile(executor, host):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM server_profiles WHERE host=?', (host,)).fetchone()
    return dict(row) if row else {'host': host, 'owner': 'vlyntro', 'customer': '', 'class': 'shared', 'monthly_cost': '',
                                  'currency': '', 'renewal': '', 'connection': '', 'remote_id': '', 'maintenance': 0, 'notes': ''}


def in_maintenance(executor, host):
    with executor.store.connection() as db:
        row = db.execute('SELECT maintenance FROM server_profiles WHERE host=?', (host,)).fetchone()
    return bool(row and row[0])


def save_profile(db, host, values):
    columns = ', '.join(values)
    db.execute(f"INSERT INTO server_profiles (host, {columns}, updated) VALUES (?, {', '.join('?' * len(values))}, ?) "
               f"ON CONFLICT(host) DO UPDATE SET {', '.join(f'{key}=excluded.{key}' for key in values)}, updated=excluded.updated",
               (host, *values.values(), now()))


def registered(executor, host):
    host = fleet_module.text(host, 63, fleet_module.SERVER_ID, label='Server ID')
    if not any(item['host'] == host for item in executor.fleet.servers()):
        raise ControlError('Server not found')
    return host


def update_profile(executor, actor, request):
    host = registered(executor, request.get('host'))
    values = {}
    owner = text(request, 'owner', 10)
    if owner:
        if owner not in OWNERS:
            raise ControlError('The owner is Vlyntro or a customer')
        values['owner'] = owner
    if 'customer' in request:
        values['customer'] = text(request, 'customer', 16)
    if (values.get('owner') or profile(executor, host)['owner']) == 'vlyntro' and 'owner' in values:
        values['customer'] = ''
    server_class = text(request, 'class', 12)
    if server_class:
        if server_class not in SERVER_CLASSES:
            raise ControlError('Choose production, demo, development or shared')
        values['class'] = server_class
    if text(request, 'monthly_cost', 20):
        values['monthly_cost'] = str(amount(text(request, 'monthly_cost', 20), 'Monthly cost'))
    currency = text(request, 'currency', 20).upper()
    if currency:
        if not CURRENCY.fullmatch(currency):
            raise ControlError('Use a three-letter currency such as USD or EUR')
        values['currency'] = currency
    renewal = text(request, 'renewal', 20)
    if renewal:
        if not DATE.fullmatch(renewal):
            raise ControlError('Enter the renewal date as YYYY-MM-DD')
        values['renewal'] = renewal
    if 'notes' in request:
        values['notes'] = text(request, 'notes', 300)
    if not values:
        raise ControlError('Nothing to update')
    with executor.store.connection(write=True) as db:
        customer = values.get('customer')
        if customer and not db.execute('SELECT 1 FROM customers WHERE id=?', (customer,)).fetchone():
            raise ControlError('Customer not found')
        if values.get('owner') == 'customer' and not (customer or profile(executor, host)['customer']):
            raise ControlError('Choose the customer who owns this server')
        save_profile(db, host, values)
        audit(executor, db, actor, host, 'server profile', 'updated', ', '.join(f'{key}={value}' for key, value in values.items()))
    return {'host': host}


def set_maintenance(executor, actor, request):
    host = registered(executor, request.get('host'))
    state = text(request, 'state', 4)
    if state not in ('on', 'off'):
        raise ControlError('Maintenance is on or off')
    reason = text(request, 'reason', 200)
    if state == 'on' and not reason:
        raise ControlError('Give a reason for the maintenance, for example the provider’s notice')
    with executor.store.connection(write=True) as db:
        save_profile(db, host, {'maintenance': 1 if state == 'on' else 0})
        audit(executor, db, actor, host, 'maintenance', 'started' if state == 'on' else 'ended', reason)
    return {'host': host, 'maintenance': state}


def link(executor, actor, request):
    """Attach a registered server to the provider server it runs on, e.g. an existing SSD Nodes VPS."""
    host = registered(executor, request.get('host'))
    row = connection(executor, text(request, 'connection', 16, True))
    remote_id = text(request, 'remote_id', 20, True)
    found = next((item for item in json.loads(row['discovered'] or '[]') if item['id'] == remote_id), None)
    if found is None:
        raise ControlError('Refresh the connection and choose one of the servers it found')
    values = {'connection': row['id'], 'remote_id': remote_id}
    if found.get('renewal_date') and DATE.fullmatch(found['renewal_date']):
        values['renewal'] = found['renewal_date']
    with executor.store.connection(write=True) as db:
        target = db.execute('SELECT attachment_mode FROM servers WHERE host=?', (host,)).fetchone()
        if target is None or target['attachment_mode'] != fleet_module.COMPOSE_ATTACHMENT:
            raise ControlError('Provider linking is unavailable for native ArcArchive attachments.')
        other = db.execute('SELECT host FROM server_profiles WHERE connection=? AND remote_id=? AND host!=?',
                           (row['id'], remote_id, host)).fetchone()
        if other:
            raise ControlError(f'That provider server is already linked to {other[0]}')
        save_profile(db, host, values)
        audit(executor, db, actor, host, 'server profile', 'linked', f'{providers.TITLES[row["provider"]]} server {remote_id}')
    return {'host': host}


def production_running(executor, host):
    with executor.store.connection() as db:
        return [row[0] for row in db.execute("SELECT project FROM instances WHERE server=? AND kind='production' "
                                             "AND status IN ('active', 'staged', 'provisioning')", (host,))]


def check_power(executor, server, project):
    if server != 'controller':
        raise ControlError('Power operations run on the controller')
    onboarding.compose_host(executor, project)
    found = profile(executor, project)
    if not found['connection'] or not found['remote_id']:
        raise ControlError('Link this server to its provider first')
    provider = connection(executor, found['connection'])['provider']
    if 'power' not in providers.ADAPTERS[provider].supports:
        raise ControlError(f'{providers.TITLES[provider]} has no power operations through its API')
    running = production_running(executor, project)
    if running and not found['maintenance']:
        raise ControlError(f'Production runs here ({", ".join(running)}). Put the server in maintenance first.')


def power_job(operation):
    def run(executor, job):
        onboarding.compose_host(executor, job['project'])
        found = profile(executor, job['project'])
        row = connection(executor, found['connection'])
        try:
            client(executor, row).power(found['remote_id'], POWER_ACTIONS[operation])
        except providers.OutcomeUnknown as error:
            raise runtime.OutcomeUnknown(str(error)) from error
        return {'detail': f'{providers.TITLES[row["provider"]]} accepted the {operation.replace("-", " ")}. '
                          'The agent reports again once the server is back.'}
    return run


def guard_maintenance(executor, original):
    def permitted(project, action, server='local'):
        if action in DEPLOYING and server not in ('local', 'controller') and in_maintenance(executor, server):
            raise ControlError('The server is in maintenance. Take it out of maintenance to deploy to it.')
        return original(project, action, server)
    return permitted


# Customers: revenue, costs and margins -----------------------------------------------

def update_account(executor, actor, request):
    customer = text(request, 'customer', 16, True)
    values = {}
    if text(request, 'monthly_revenue', 20):
        values['monthly_revenue'] = str(amount(text(request, 'monthly_revenue', 20), 'Monthly revenue'))
    currency = text(request, 'currency', 20).upper()
    if currency:
        if not CURRENCY.fullmatch(currency):
            raise ControlError('Use a three-letter currency such as USD or EUR')
        values['currency'] = currency
    renewal = text(request, 'renewal', 20)
    if renewal:
        if not DATE.fullmatch(renewal):
            raise ControlError('Enter the renewal date as YYYY-MM-DD')
        values['renewal'] = renewal
    if not values:
        raise ControlError('Nothing to update')
    with executor.store.connection(write=True) as db:
        if not db.execute('SELECT 1 FROM customers WHERE id=?', (customer,)).fetchone():
            raise ControlError('Customer not found')
        columns = ', '.join(values)
        db.execute(f"INSERT INTO customer_accounts (customer, {columns}, updated) VALUES (?, {', '.join('?' * len(values))}, ?) "
                   f"ON CONFLICT(customer) DO UPDATE SET {', '.join(f'{key}=excluded.{key}' for key in values)}, updated=excluded.updated",
                   (customer, *values.values(), now()))
        audit(executor, db, actor, customer, 'customer account', 'updated', ', '.join(f'{key}={value}' for key, value in values.items()))
    return {'customer': customer}


def economics(db):
    """Estimated monthly cost and margin per customer.

    A customer-owned server's cost is theirs in full. A shared (Vlyntro-owned) server's cost is split evenly across
    the customers with an instance on it; with none, it is overhead. Margins are only computed within one currency.
    """
    customers = {row['id']: {'id': row['id'], 'company': row['company'], 'stage': row['stage'], 'costs': {}, 'servers': []}
                 for row in db.execute('SELECT id, company, stage FROM customers')}
    accounts = {row['customer']: dict(row) for row in db.execute('SELECT * FROM customer_accounts')}
    placements = {}
    for row in db.execute("SELECT DISTINCT server, customer FROM instances WHERE status NOT IN ('retired', 'failed')"):
        placements.setdefault(row['server'], set()).add(row['customer'])
    overhead = {}
    for row in db.execute("SELECT * FROM server_profiles WHERE monthly_cost != '' AND currency != ''"):
        cost, currency = Decimal(row['monthly_cost']), row['currency']
        owners = [row['customer']] if row['owner'] == 'customer' and row['customer'] in customers else \
            sorted(customer for customer in placements.get(row['host'], ()) if customer in customers)
        if not owners:
            overhead[currency] = overhead.get(currency, Decimal('0')) + cost
            continue
        share = (cost / len(owners)).quantize(Decimal('0.01'))
        for customer in owners:
            entry = customers[customer]
            entry['costs'][currency] = entry['costs'].get(currency, Decimal('0')) + share
            entry['servers'].append({'host': row['host'], 'share': str(share), 'currency': currency,
                                     'dedicated': row['owner'] == 'customer'})
    result = []
    for customer, entry in customers.items():
        account = accounts.get(customer, {})
        revenue, currency = account.get('monthly_revenue', ''), account.get('currency', '')
        costs = {key: str(value) for key, value in entry['costs'].items()}
        margin = None
        if revenue and currency and set(entry['costs']) <= {currency}:
            margin = str(Decimal(revenue) - entry['costs'].get(currency, Decimal('0')))
        result.append({**entry, 'costs': costs, 'revenue': revenue, 'currency': currency, 'renewal': account.get('renewal', ''),
                       'margin': margin, 'mixed': bool(revenue and set(entry['costs']) - {currency})})
    totals = {}
    for entry in result:
        if entry['revenue'] and entry['currency']:
            total = totals.setdefault(entry['currency'], {'revenue': Decimal('0'), 'cost': Decimal('0')})
            total['revenue'] += Decimal(entry['revenue'])
        for currency, value in entry['costs'].items():
            totals.setdefault(currency, {'revenue': Decimal('0'), 'cost': Decimal('0')})['cost'] += Decimal(value)
    for currency, value in overhead.items():
        totals.setdefault(currency, {'revenue': Decimal('0'), 'cost': Decimal('0')})['cost'] += value
    return {'customers': sorted(result, key=lambda item: item['company'].lower()),
            'overhead': {key: str(value) for key, value in overhead.items()},
            'totals': {key: {'revenue': str(value['revenue']), 'cost': str(value['cost']),
                             'margin': str(value['revenue'] - value['cost'])} for key, value in totals.items()}}


def renewals(db, horizon_days=60):
    today = time.strftime('%Y-%m-%d', time.gmtime())
    limit = time.strftime('%Y-%m-%d', time.gmtime(now() + horizon_days * 86400))
    items = [{'kind': 'server', 'subject': row['host'], 'date': row['renewal'], 'amount': row['monthly_cost'], 'currency': row['currency']}
             for row in db.execute("SELECT * FROM server_profiles WHERE renewal != ''")]
    items += [{'kind': 'customer', 'subject': row['company'], 'customer': row['customer'], 'date': row['renewal'],
               'amount': row['monthly_revenue'], 'currency': row['currency']}
              for row in db.execute("SELECT a.*, c.company FROM customer_accounts a JOIN customers c ON c.id=a.customer "
                                    "WHERE a.renewal != ''")]
    for item in items:
        item['overdue'] = item['date'] < today
    return sorted((item for item in items if item['date'] <= limit), key=lambda item: item['date'])


def capacity(executor):
    """Fleet totals from the latest reports, by server class."""
    import features
    classes = {}
    for row in executor.fleet.servers():
        summary = features.host_summary(executor.fleet.snapshot(row['host'])[0])
        entry = classes.setdefault(profile(executor, row['host'])['class'], {'servers': 0, 'cpus': 0, 'memory_total': 0,
                                                                              'memory_used': 0, 'disk_total': 0, 'disk_used': 0})
        entry['servers'] += 1
        for key, source in (('cpus', 'cpu_count'), ('memory_total', 'memory_total'), ('memory_used', 'memory_used'),
                            ('disk_total', 'disk_total'), ('disk_used', 'disk_used')):
            entry[key] += summary.get(source) or 0
    return classes


def infrastructure_view(executor, actor, operator, request):
    servers = []
    connections = {}
    with executor.store.connection() as db:
        for row in db.execute('SELECT id, provider, label FROM provider_connections'):
            connections[row['id']] = {'provider': row['provider'], 'label': row['label'], 'title': providers.TITLES[row['provider']]}
        profiles = {row['host']: dict(row) for row in db.execute('SELECT * FROM server_profiles')}
        money_view = economics(db)
        due = renewals(db)
    for row in executor.fleet.servers():
        found = profiles.get(row['host']) or profile(executor, row['host'])
        linked = connections.get(found['connection'])
        supports = providers.ADAPTERS[linked['provider']].supports if linked else frozenset()
        servers.append({'host': row['host'], 'label': row['label'], 'presence': row['presence'], 'environment': row['environment'],
                        **{key: found[key] for key in ('owner', 'customer', 'class', 'monthly_cost', 'currency', 'renewal',
                                                       'maintenance', 'notes', 'remote_id')},
                        'provider': linked['title'] if linked else row.get('provider') or 'Manual',
                        'connection': found['connection'] if linked else '', 'power': 'power' in supports and bool(found['remote_id']),
                        'production': production_running(executor, row['host'])})
    if not operator:
        money_view = {'customers': [], 'overhead': {}, 'totals': {}}
        for item in servers:
            item['notes'] = ''
    return {'servers': servers, 'economics': money_view, 'renewals': due if operator else [], 'capacity': capacity(executor)}


def install(executor, state_dir):
    executor.views.update(providers=providers_view, provisions=provisions_view, infrastructure=infrastructure_view)
    executor.operator_routes.update({'provider-connect': connect, 'provider-refresh': refresh, 'provider-disconnect': disconnect,
                                     'spending-settings': save_spending, 'provision-quote': quote, 'provision-approve': approve,
                                     'provision-cancel': cancel, 'provision-check': reconcile, 'server-profile': update_profile,
                                     'server-maintenance': set_maintenance, 'server-link': link, 'customer-account': update_account})
    executor.job_actions['purchase'] = {'controller': purchase_job, 'check': check_purchase}
    for action in POWER_ACTIONS:
        executor.job_actions[action] = {'controller': power_job(action), 'check': check_power}
    executor.permitted = guard_maintenance(executor, executor.permitted)
    original = executor.remote_actions

    def remote_actions(server, project):
        actions = original(server, project)
        return actions + ['purchase', *POWER_ACTIONS] if server == 'controller' else actions
    executor.remote_actions = remote_actions
