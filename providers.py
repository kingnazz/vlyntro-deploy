"""Provider-independent server adapters.

Each adapter calls only endpoints verified against the provider's official documentation (see
docs/phase-5/plan.md, section 2) and declares what it supports; anything else is refused before a request is
made. The HTTP transport is injected: the controller uses ``HttpTransport``, tests use ``provider_mocks``.

Nothing here deletes a server: Deploy never cancels a subscription.
"""
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from control import ControlError

RESPONSE_LIMIT = 4 * 1024 * 1024
MARKER = re.compile(r'[a-f0-9]{16,32}')
NAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
POWER = ('reboot', 'power_off', 'power_on')
MANAGED_BY = 'vlyntro-deploy'


class ProviderError(ControlError):
    """The provider answered and refused: nothing was changed by this request."""

    def __init__(self, message, status=0, code=''):
        super().__init__(message)
        self.status, self.code = status, code


class OutcomeUnknown(ControlError):
    """A changing request was sent but no definite answer came back: it may or may not have taken effect."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HttpTransport:
    """HTTPS only, to the adapter's fixed host, no redirects, bounded time and response size."""

    def __init__(self, timeout=20, limit=RESPONSE_LIMIT):
        self.timeout, self.limit = timeout, limit
        self.opener = urllib.request.build_opener(_NoRedirect())

    def __call__(self, method, url, token, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            **({'Authorization': f'Bearer {token}'} if token else {}), 'Accept': 'application/json', 'User-Agent': 'vlyntro-deploy',
            **({'Content-Type': 'application/json'} if data is not None else {})})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(self.limit + 1)
                status = response.status
        except urllib.error.HTTPError as error:
            raw, status = error.read(self.limit + 1), error.code
        if len(raw) > self.limit:
            raise ValueError('Provider response too large')
        try:
            return status, json.loads(raw) if raw.strip() else {}
        except ValueError:
            return status, {}


def money(value):
    """Provider prices as Decimal; Hetzner sends strings, DigitalOcean numbers."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ProviderError('The provider returned an unreadable price') from error
    if not amount.is_finite() or amount < 0:
        raise ProviderError('The provider returned an unreadable price')
    return amount.quantize(Decimal('0.01'))


class Adapter:
    key = 'manual'
    title = 'Manual'
    base = ''
    supports = frozenset()
    mutating = frozenset({'POST', 'PUT', 'DELETE'})

    def __init__(self, token='', transport=None):
        self.token = token
        self.transport = transport or HttpTransport()

    def require(self, capability):
        if capability not in self.supports:
            raise ControlError(f'{self.title} does not support this through its API')

    def call(self, method, path, body=None, query=None, ok=(200,)):
        url = self.base + path + ('?' + urllib.parse.urlencode(query, doseq=True) if query else '')
        try:
            status, payload = self.transport(method, url, self.token, body)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError, ValueError) as error:
            if method in self.mutating:
                raise OutcomeUnknown(f'No answer from {self.title} after the request was sent. '
                                     'Check with the provider before trying again.') from error
            raise ProviderError(f'{self.title} could not be reached') from error
        if status in ok:
            return payload if isinstance(payload, (dict, list)) else {}
        # A 5xx to a changing request may still have taken effect on the provider's side.
        if method in self.mutating and status >= 500:
            raise OutcomeUnknown(f'{self.title} returned {status} after the request was sent. Check with the provider.')
        error = payload.get('error') if isinstance(payload, dict) and isinstance(payload.get('error'), dict) else {}
        code = str(error.get('code') or (payload.get('id') if isinstance(payload, dict) else '') or '')[:60]
        if status in (401, 403):
            raise ProviderError(f'{self.title} rejected the token', status, code)
        if status == 429:
            raise ProviderError(f'{self.title} rate limit reached. Try again later.', status, code)
        raise ProviderError(f'{self.title} refused the request ({status}{", " + code if code else ""})', status, code)

    # Interface. Each returns normalized dictionaries, never raw provider objects.

    def check(self):
        self.require('discover')
        self.servers()
        return True

    def catalog(self):
        raise ControlError(f'{self.title} has no plan catalog through its API')

    def servers(self):
        raise ControlError(f'{self.title} has no server list through its API')

    def server(self, remote_id):
        raise ControlError(f'{self.title} has no server details through its API')

    def find(self, marker):
        raise ControlError(f'{self.title} cannot look servers up by marker')

    def ensure_ssh_key(self, name, public_key):
        raise ControlError(f'{self.title} has no SSH key API')

    def delete_ssh_key(self, key_id):
        raise ControlError(f'{self.title} has no SSH key API')

    def create(self, name, region, plan, image, ssh_key, user_data, marker):
        raise ControlError(f'{self.title} cannot create servers through its API')

    def power(self, remote_id, action):
        raise ControlError(f'{self.title} has no power operations through its API')


def _remote_id(value):
    value = str(value)
    if not re.fullmatch(r'[0-9]{1,20}', value):
        raise ControlError('Invalid provider server ID')
    return value


class Hetzner(Adapter):
    key, title, base = 'hetzner', 'Hetzner Cloud', 'https://api.hetzner.cloud/v1'
    supports = frozenset({'discover', 'catalog', 'create', 'ssh_keys', 'power', 'find'})
    LABEL = 'vlyntro-intent'

    def pages(self, path, field, query=None):
        items, page = [], 1
        while page and page <= 20:
            payload = self.call('GET', path, query={**(query or {}), 'page': page, 'per_page': 50})
            items += payload.get(field) or []
            page = ((payload.get('meta') or {}).get('pagination') or {}).get('next_page')
        return items

    @staticmethod
    def normal(item):
        ipv4 = ((item.get('public_net') or {}).get('ipv4') or {}).get('ip') or ''
        return {'id': str(item.get('id')), 'name': item.get('name', ''), 'status': item.get('status', 'unknown'),
                'address': ipv4, 'region': ((item.get('location') or {}).get('name')) or '',
                'plan': (item.get('server_type') or {}).get('name', ''), 'marker': (item.get('labels') or {}).get(Hetzner.LABEL, ''),
                'renewal': 0}

    def catalog(self):
        currency = ((self.call('GET', '/pricing').get('pricing') or {}).get('currency') or 'EUR')[:3].upper()
        regions = [{'id': item['name'], 'name': f'{item.get("city") or item["name"]}, {item.get("country", "")}'.strip(', ')}
                   for item in self.pages('/locations', 'locations') if item.get('name')]
        plans = []
        for item in self.pages('/server_types', 'server_types'):
            prices = {}
            for price in item.get('prices') or []:
                if (price.get('deprecation') or {}).get('unavailable_after'):
                    continue
                prices[price.get('location')] = str(money((price.get('price_monthly') or {}).get('gross')))
            if prices and item.get('architecture', 'x86') == 'x86':
                plans.append({'id': item['name'], 'cpus': item.get('cores'), 'memory_gb': item.get('memory'),
                              'disk_gb': item.get('disk'), 'prices': prices})
        images = [{'id': item['name'], 'name': item.get('description') or item['name']}
                  for item in self.pages('/images', 'images', {'type': 'system', 'status': 'available', 'architecture': 'x86'})
                  if item.get('os_flavor') == 'ubuntu' and item.get('name')]
        return {'currency': currency, 'regions': regions, 'plans': plans, 'images': images}

    def servers(self):
        return [self.normal(item) for item in self.pages('/servers', 'servers')]

    def server(self, remote_id):
        return self.normal(self.call('GET', f'/servers/{_remote_id(remote_id)}').get('server') or {})

    def find(self, marker):
        if not MARKER.fullmatch(marker):
            raise ControlError('Invalid intent marker')
        return [self.normal(item) for item in self.pages('/servers', 'servers', {'label_selector': f'{self.LABEL}=={marker}'})]

    def ensure_ssh_key(self, name, public_key):
        for item in self.pages('/ssh_keys', 'ssh_keys', {'name': name}):
            if item.get('public_key', '').split()[:2] == public_key.split()[:2]:
                return str(item['id'])
            raise ControlError(f'An SSH key named {name} with a different key exists in {self.title}')
        created = self.call('POST', '/ssh_keys', {'name': name, 'public_key': public_key, 'labels': {'managed-by': MANAGED_BY}},
                            ok=(201,))
        return str(created['ssh_key']['id'])

    def delete_ssh_key(self, key_id):
        self.call('DELETE', f'/ssh_keys/{_remote_id(key_id)}', ok=(204,))

    def create(self, name, region, plan, image, ssh_key, user_data, marker):
        try:
            created = self.call('POST', '/servers', {
                'name': name, 'server_type': plan, 'image': image, 'location': region, 'ssh_keys': [ssh_key],
                'user_data': user_data, 'start_after_create': True,
                'labels': {self.LABEL: marker, 'managed-by': MANAGED_BY}}, ok=(201,))
        except ProviderError as error:
            if error.code == 'uniqueness_error':
                raise ProviderError(f'A server named {name} already exists in this {self.title} project', error.status, error.code)
            raise
        return self.normal(created.get('server') or {})

    def power(self, remote_id, action):
        path = {'reboot': 'reboot', 'power_off': 'poweroff', 'power_on': 'poweron'}[action]
        self.call('POST', f'/servers/{_remote_id(remote_id)}/actions/{path}', {}, ok=(201,))


class DigitalOcean(Adapter):
    key, title, base = 'digitalocean', 'DigitalOcean', 'https://api.digitalocean.com/v2'
    supports = frozenset({'discover', 'catalog', 'create', 'ssh_keys', 'power', 'find'})
    TAG = 'vlyntro-intent:'

    def pages(self, path, field, query=None):
        items, page = [], 1
        while page <= 20:
            payload = self.call('GET', path, query={**(query or {}), 'page': page, 'per_page': 100})
            batch = payload.get(field) or []
            items += batch
            if not ((payload.get('links') or {}).get('pages') or {}).get('next') or not batch:
                break
            page += 1
        return items

    @classmethod
    def normal(cls, item):
        public = [net.get('ip_address') for net in ((item.get('networks') or {}).get('v4') or []) if net.get('type') == 'public']
        marker = next((tag[len(cls.TAG):] for tag in item.get('tags') or [] if tag.startswith(cls.TAG)), '')
        return {'id': str(item.get('id')), 'name': item.get('name', ''), 'status': item.get('status', 'unknown'),
                'address': (public or [''])[0], 'region': (item.get('region') or {}).get('slug', ''),
                'plan': item.get('size_slug', ''), 'marker': marker, 'renewal': 0}

    def catalog(self):
        regions = [{'id': item['slug'], 'name': item.get('name') or item['slug']}
                   for item in self.pages('/regions', 'regions') if item.get('available') and item.get('slug')]
        plans = [{'id': item['slug'], 'cpus': item.get('vcpus'), 'memory_gb': round((item.get('memory') or 0) / 1024, 2),
                  'disk_gb': item.get('disk'), 'prices': {region: str(money(item.get('price_monthly'))) for region in item.get('regions') or []}}
                 for item in self.pages('/sizes', 'sizes') if item.get('available') and item.get('slug')]
        images = [{'id': item['slug'], 'name': f'{item.get("distribution", "")} {item.get("name", "")}'.strip()}
                  for item in self.pages('/images', 'images', {'type': 'distribution'})
                  if item.get('distribution') == 'Ubuntu' and item.get('slug')]
        return {'currency': 'USD', 'regions': regions, 'plans': plans, 'images': images}

    def servers(self):
        return [self.normal(item) for item in self.pages('/droplets', 'droplets')]

    def server(self, remote_id):
        return self.normal(self.call('GET', f'/droplets/{_remote_id(remote_id)}').get('droplet') or {})

    def find(self, marker):
        if not MARKER.fullmatch(marker):
            raise ControlError('Invalid intent marker')
        return [self.normal(item) for item in self.pages('/droplets', 'droplets', {'tag_name': self.TAG + marker})]

    def ensure_ssh_key(self, name, public_key):
        for item in self.pages('/account/keys', 'ssh_keys'):
            if item.get('public_key', '').split()[:2] == public_key.split()[:2]:
                return str(item['id'])
        created = self.call('POST', '/account/keys', {'name': name, 'public_key': public_key}, ok=(201,))
        return str(created['ssh_key']['id'])

    def delete_ssh_key(self, key_id):
        self.call('DELETE', f'/account/keys/{_remote_id(key_id)}', ok=(204,))

    def create(self, name, region, plan, image, ssh_key, user_data, marker):
        created = self.call('POST', '/droplets', {
            'name': name, 'region': region, 'size': plan, 'image': image, 'ssh_keys': [int(_remote_id(ssh_key))],
            'user_data': user_data, 'tags': [self.TAG + marker, MANAGED_BY]}, ok=(202,))
        return self.normal(created.get('droplet') or {})

    def power(self, remote_id, action):
        self.call('POST', f'/droplets/{_remote_id(remote_id)}/actions', {'type': action}, ok=(201,))


class SSDNodes(Adapter):
    """Existing servers only: the API has no create, plans, prices or SSH keys."""
    key, title, base = 'ssdnodes', 'SSD Nodes', 'https://api.ssdnodes.com'
    supports = frozenset({'discover', 'power', 'renewal'})

    @staticmethod
    def _rows(payload):
        if isinstance(payload, list):
            return payload
        for key in ('data', 'servers', 'items'):
            if isinstance(payload.get(key), list):
                return payload[key]
        return []

    def servers(self):
        rows, page = [], 1
        while page <= 20:
            batch = self._rows(self.call('GET', '/servers', query={'page_id': page, 'items_per_page': 50}))
            rows += batch
            if len(batch) < 50:
                break
            page += 1
        found = []
        for item in rows:
            if not isinstance(item, dict) or not re.fullmatch(r'[0-9]{1,20}', str(item.get('id', ''))):
                continue
            found.append({'id': str(item['id']), 'name': str(item.get('domain') or item['id'])[:80],
                          'status': str(item.get('domainstatus') or 'unknown').lower()[:30], 'address': '', 'region': '',
                          'plan': str(item.get('billingcycle') or '')[:30], 'marker': '',
                          'renewal_date': str(item.get('nextduedate') or '')[:10]})
        return found

    def server(self, remote_id):
        item = self.call('GET', f'/servers/{_remote_id(remote_id)}')
        item = item[0] if isinstance(item, list) and item else item
        return {'id': str(remote_id), 'name': str(item.get('name') or remote_id)[:80], 'status': str(item.get('state') or 'unknown')[:30],
                'address': str(item.get('ip') or '')[:45], 'region': '', 'plan': '', 'marker': '',
                'os': str(item.get('operatingsystem') or '')[:60],
                'cpus': item.get('cpu'), 'memory': item.get('mem'), 'disk': item.get('disk')}

    def power(self, remote_id, action):
        path = {'reboot': 'restart', 'power_off': 'stop', 'power_on': 'start'}[action]
        self.call('POST', f'/servers/{_remote_id(remote_id)}/action/{path}', ok=(200,))


ADAPTERS = {adapter.key: adapter for adapter in (Hetzner, DigitalOcean, SSDNodes)}
TITLES = {'manual': 'Manual', **{key: adapter.title for key, adapter in ADAPTERS.items()}}


def adapter(provider, token, transport=None):
    if provider not in ADAPTERS:
        raise ControlError('Choose a supported provider')
    return ADAPTERS[provider](token, transport)


def cloud_init(host_private, host_public):
    """User data that installs a host key Deploy generated, so its fingerprint is known before the server boots."""
    if not host_public.startswith('ssh-ed25519 ') or '-----BEGIN OPENSSH PRIVATE KEY-----' not in host_private:
        raise ControlError('Invalid host key')
    body = '\n'.join('      ' + line for line in host_private.strip().splitlines())
    return ('#cloud-config\nssh_deletekeys: true\nssh_genkeytypes: []\nssh_keys:\n'
            f'  ed25519_private: |\n{body}\n  ed25519_public: {host_public.strip()}\n')
