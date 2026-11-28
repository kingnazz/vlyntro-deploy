"""Phase 5 controller module: provider connections and their catalog.

Provider tokens are sealed to the controller (and the offline recovery key) and opened only inside the
controller process to make a request. No view returns a token; the dashboard and the browser never hold one.
Catalog and discovery data are fetched by an explicit operator refresh and cached, so rendering a page never
calls a provider.
"""
import base64
import json
import re
import secrets
import time

import providers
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


def install(executor, state_dir):
    executor.views['providers'] = providers_view
    executor.operator_routes.update({'provider-connect': connect, 'provider-refresh': refresh, 'provider-disconnect': disconnect})
