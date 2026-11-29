"""Stateful stand-ins for the provider APIs, shaped like the documented responses. Tests and the preview only.

Never shipped in the image (see Dockerfile). ``calls`` records every request so tests can prove, for example,
that a purchase was sent exactly once.
"""
import itertools
import re
import urllib.parse

TOKEN = 'mock-token-0123456789'


class Lost(OSError):
    """The request reached the provider but the answer never came back."""


class Mock:
    def __init__(self, token=TOKEN):
        self.token = token
        self.calls = []
        self.servers = {}
        self.keys = {}
        self.ids = itertools.count(1001)
        self.fail = {}        # (method, path prefix) -> 'lost' | 'lost-before' | int status
        self.prices = {}

    def __call__(self, method, url, token, body=None):
        parts = urllib.parse.urlsplit(url)
        path, query = parts.path, dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append((method, path, query, body))
        for (fail_method, prefix), mode in list(self.fail.items()):
            if fail_method == method and path.startswith(prefix):
                if mode == 'lost-before':
                    raise Lost('connection reset')
                if isinstance(mode, int):
                    return mode, {'error': {'code': 'server_error', 'message': 'mock'}}
        if token != self.token:
            return 401, {'error': {'code': 'unauthorized', 'message': 'invalid token'}}
        status, payload = self.route(method, path, query, body or {})
        if any(mode == 'lost' and method == fail_method and path.startswith(prefix)
               for (fail_method, prefix), mode in self.fail.items()):
            raise Lost('timed out reading the response')
        return status, payload

    def posts(self, path):
        return [call for call in self.calls if call[0] == 'POST' and call[1] == path]


class Hetzner(Mock):
    BASE = '/v1'

    def __init__(self, token=TOKEN):
        super().__init__(token)
        self.prices = {'cx22': '4.51', 'cx32': '7.73', 'cx42': '18.92'}

    def route(self, method, path, query, body):
        path = path[len(self.BASE):]
        meta = {'meta': {'pagination': {'page': 1, 'per_page': 50, 'next_page': None, 'last_page': 1}}}
        if method == 'GET' and path == '/pricing':
            return 200, {'pricing': {'currency': 'EUR'}}
        if method == 'GET' and path == '/locations':
            return 200, {'locations': [{'name': 'hil', 'city': 'Hillsboro, OR', 'country': 'US'},
                                       {'name': 'fsn1', 'city': 'Falkenstein', 'country': 'DE'}], **meta}
        if method == 'GET' and path == '/server_types':
            return 200, {'server_types': [
                {'name': name, 'cores': cores, 'memory': memory, 'disk': disk, 'architecture': 'x86',
                 'prices': [{'location': where, 'price_monthly': {'net': price, 'gross': price}} for where in ('hil', 'fsn1')]}
                for (name, price), (cores, memory, disk) in zip(self.prices.items(), ((2, 4, 40), (4, 8, 80), (8, 16, 160)))
            ] + [{'name': 'cax11', 'cores': 2, 'memory': 4, 'disk': 40, 'architecture': 'arm',
                  'prices': [{'location': 'fsn1', 'price_monthly': {'net': '3.95', 'gross': '3.95'}}]}], **meta}
        if method == 'GET' and path == '/images':
            return 200, {'images': [{'name': 'ubuntu-24.04', 'description': 'Ubuntu 24.04', 'os_flavor': 'ubuntu'},
                                    {'name': 'debian-12', 'description': 'Debian 12', 'os_flavor': 'debian'}], **meta}
        if method == 'GET' and path == '/ssh_keys':
            return 200, {'ssh_keys': [key for key in self.keys.values() if key['name'] == query.get('name', key['name'])], **meta}
        if method == 'POST' and path == '/ssh_keys':
            key = {'id': next(self.ids), 'name': body['name'], 'public_key': body['public_key']}
            self.keys[key['id']] = key
            return 201, {'ssh_key': key}
        if method == 'DELETE' and re.fullmatch(r'/ssh_keys/\d+', path):
            return (204, {}) if self.keys.pop(int(path.rsplit('/', 1)[1]), None) else (404, {'error': {'code': 'not_found'}})
        if method == 'GET' and path == '/servers':
            items = list(self.servers.values())
            selector = query.get('label_selector', '')
            if selector:
                key, value = selector.split('==')
                items = [item for item in items if item['labels'].get(key) == value]
            return 200, {'servers': items, **meta}
        if method == 'POST' and path == '/servers':
            if any(item['name'] == body['name'] for item in self.servers.values()):
                return 409, {'error': {'code': 'uniqueness_error', 'message': 'server name is already used'}}
            server = {'id': next(self.ids), 'name': body['name'], 'status': 'initializing', 'labels': body.get('labels', {}),
                      'public_net': {'ipv4': {'ip': f'203.0.113.{len(self.servers) + 10}'}}, 'location': {'name': body['location']},
                      'server_type': {'name': body['server_type']}, 'user_data': body.get('user_data', '')}
            self.servers[server['id']] = server
            return 201, {'server': server, 'action': {'id': next(self.ids), 'status': 'running'}, 'root_password': None}
        match = re.fullmatch(r'/servers/(\d+)(/actions/(\w+))?', path)
        if match and int(match.group(1)) in self.servers:
            server = self.servers[int(match.group(1))]
            if method == 'GET' and not match.group(2):
                return 200, {'server': {**server, 'status': 'running'}}
            if method == 'POST' and match.group(3) in ('reboot', 'poweroff', 'poweron'):
                server['status'] = {'poweroff': 'off'}.get(match.group(3), 'running')
                return 201, {'action': {'id': next(self.ids), 'command': match.group(3), 'status': 'running'}}
        return 404, {'error': {'code': 'not_found', 'message': 'not found'}}


class DigitalOcean(Mock):
    BASE = '/v2'

    def route(self, method, path, query, body):
        path = path[len(self.BASE):]
        if method == 'GET' and path == '/regions':
            return 200, {'regions': [{'slug': 'sfo3', 'name': 'San Francisco 3', 'available': True},
                                     {'slug': 'nyc1', 'name': 'New York 1', 'available': False}], 'links': {}}
        if method == 'GET' and path == '/sizes':
            return 200, {'sizes': [{'slug': 's-2vcpu-4gb', 'vcpus': 2, 'memory': 4096, 'disk': 80, 'price_monthly': 24.0,
                                    'regions': ['sfo3'], 'available': True}], 'links': {}}
        if method == 'GET' and path == '/images':
            return 200, {'images': [{'slug': 'ubuntu-24-04-x64', 'distribution': 'Ubuntu', 'name': '24.04 (LTS) x64'},
                                    {'slug': 'fedora-41-x64', 'distribution': 'Fedora', 'name': '41 x64'}], 'links': {}}
        if method == 'GET' and path == '/account/keys':
            return 200, {'ssh_keys': list(self.keys.values()), 'links': {}}
        if method == 'POST' and path == '/account/keys':
            key = {'id': next(self.ids), 'name': body['name'], 'public_key': body['public_key']}
            self.keys[key['id']] = key
            return 201, {'ssh_key': key}
        if method == 'GET' and path == '/droplets':
            items = list(self.servers.values())
            if query.get('tag_name'):
                items = [item for item in items if query['tag_name'] in item['tags']]
            return 200, {'droplets': items, 'links': {}, 'meta': {'total': len(items)}}
        if method == 'POST' and path == '/droplets':
            droplet = {'id': next(self.ids), 'name': body['name'], 'status': 'new', 'tags': body.get('tags', []),
                       'networks': {'v4': []}, 'region': {'slug': body['region']}, 'size_slug': body['size']}
            self.servers[droplet['id']] = droplet
            return 202, {'droplet': droplet, 'links': {'actions': []}}
        match = re.fullmatch(r'/droplets/(\d+)(/actions)?', path)
        if match and int(match.group(1)) in self.servers:
            droplet = self.servers[int(match.group(1))]
            if method == 'GET' and not match.group(2):
                return 200, {'droplet': {**droplet, 'status': 'active',
                                         'networks': {'v4': [{'ip_address': '10.0.0.5', 'type': 'private'},
                                                             {'ip_address': '198.51.100.20', 'type': 'public'}]}}}
            if method == 'POST' and match.group(2):
                return 201, {'action': {'id': next(self.ids), 'type': body.get('type'), 'status': 'in-progress'}}
        return 404, {'id': 'not_found', 'message': 'not found'}


class SSDNodes(Mock):
    def __init__(self, token=TOKEN):
        super().__init__(token)
        self.servers = {1234: {'id': 1234, 'domain': 'vlyntro-core-01', 'regdate': '2026-01-04', 'billingcycle': 'Annually',
                               'nextduedate': '2027-01-04', 'domainstatus': 'Active',
                               'detail': {'name': 'vlyntro-core-01', 'state': 'online', 'ip': '162.35.14.137',
                                          'operatingsystem': 'Ubuntu 24.04', 'mem': '16', 'cpu': '4', 'disk': '320'}}}

    def route(self, method, path, query, body):
        if method == 'GET' and path == '/servers':
            return 200, [{key: value for key, value in item.items() if key != 'detail'} for item in self.servers.values()]
        match = re.fullmatch(r'/servers/(\d+)(/action/(start|stop|restart))?', path)
        if match and int(match.group(1)) in self.servers:
            if method == 'GET' and not match.group(2):
                return 200, self.servers[int(match.group(1))]['detail']
            if method == 'POST' and match.group(3):
                return 200, [{'status': 'success', 'msg': 'Service action successfully completed'}]
        return 404, {'status': 'error', 'msg': 'Not found'}


MOCKS = {'hetzner': Hetzner, 'digitalocean': DigitalOcean, 'ssdnodes': SSDNodes}
