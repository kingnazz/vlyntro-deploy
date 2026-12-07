import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import app
import executor
from access import Access
from test_lifecycle import add_host
from test_package import reference
from testkit import Harness

OP, VIEW, AUD = 'operator@example.test', 'viewer@example.test', 'c' * 64


class ConsoleTests(unittest.TestCase):
    """The fleet console over real HTTP: pages, form security and credential handling."""

    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        keys = SimpleNamespace(get_signing_key_from_jwt=lambda value: SimpleNamespace(key=cls.key.public_key()))
        cls.gate = Access('test-team', AUD, VIEW, OP, keys)

    def token(self, email):
        # Access issues one assertion per session; the CSRF token is bound to it, so reuse one per identity.
        cache = self.__dict__.setdefault('tokens', {})
        if email not in cache:
            cache[email] = self.mint(email)
        return cache[email]

    def mint(self, email):
        stamp = int(time.time())
        return jwt.encode({'email': email, 'aud': [AUD], 'iss': self.gate.issuer, 'exp': stamp + 300, 'iat': stamp,
                           'sub': email, 'type': 'app'}, self.key, algorithm='RS256', headers={'kid': 'k'})

    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.h.executor.access = self.gate
        self.h.access = self.gate
        self.h.request = lambda route, auth=OP, **fields: self.h.executor.handle({'route': route, 'assertion': self.token(auth), **fields})
        add_host(self.h, 'vlyntro-core-01')
        self.h.request('template-register', manifest=json.dumps(reference()))
        control = self.h.root / 'control.sock'
        self.controller = executor.serve(control, executor.RequestHandler, self.h.executor)
        threading.Thread(target=self.controller.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.controller.shutdown(), self.controller.server_close()))
        env = patch.dict(os.environ, {'CSRF_SECRET': 'z' * 32, 'DB_PATH': str(self.h.root / 'app.db')})
        env.start()
        self.addCleanup(env.stop)
        handler = type('Console', (app.Handler,), {'access': self.gate, 'control_socket': str(control), 'fleet_mode': True,
                                                    'public_origin': 'https://deploy.example.test'})
        self.server = app.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.handler = handler

    def fetch(self, path, email=OP, data=None, origin='https://deploy.example.test'):
        headers = {'Cf-Access-Jwt-Assertion': self.token(email)}
        if data is not None:
            headers['Origin'] = origin
            data = urllib.parse.urlencode(data).encode()
        request = urllib.request.Request(self.url + path, data=data, headers=headers)
        opener = urllib.request.build_opener(type('NoRedirect', (urllib.request.HTTPRedirectHandler,),
                                                  {'redirect_request': lambda *args, **kwargs: None}))
        try:
            with opener.open(request) as response:
                return response.status, response.read().decode(), dict(response.headers)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode(), dict(error.headers)

    def csrf(self, email=OP):
        instance = object.__new__(self.handler)
        instance.assertion = self.token(email)
        return instance.csrf()

    def test_pages_render_for_viewers_without_operator_controls(self):
        for path in ('/', '/customers', '/customers/new-demo', '/servers', '/servers/vlyntro-core-01', '/applications',
                     '/resources', '/deployments', '/backups', '/alerts', '/audit', '/activity', '/settings', '/more',
                     '/servers/new', '/servers/new/buy', '/servers/new/existing'):
            with self.subTest(path):
                status, body, headers = self.fetch(path, VIEW)
                self.assertEqual(status, 200)
                self.assertIn("font-src 'self'", headers['Content-Security-Policy'])
                self.assertNotIn('<script', body)
        self.assertNotIn('action="/control/register"', self.fetch('/servers/new/existing', VIEW)[1])
        self.assertIn('action="/control/register"', self.fetch('/servers/new/existing', OP)[1])
        self.assertNotIn('href="/servers/new"', self.fetch('/servers', VIEW)[1])
        self.assertEqual(self.fetch('/servers/nope', OP)[0], 404)
        self.assertEqual(self.fetch('/../etc/passwd', OP)[0], 404)

    def test_forms_enforce_origin_csrf_role_and_field_allowlist(self):
        good = {'csrf': self.csrf(), 'back': '/customers', 'company': 'Northwind Glass', 'email': 'dana@northwind.example'}
        self.assertEqual(self.fetch('/control/customer-create', data=good, origin='https://evil.example')[0], 403)
        self.assertEqual(self.fetch('/control/customer-create', data={**good, 'csrf': 'wrong'})[0], 403)
        self.assertEqual(self.fetch('/control/customer-create', VIEW, data={**good, 'csrf': self.csrf(VIEW)})[0], 403)
        self.assertEqual(self.fetch('/control/customer-create', data={**good, 'stage': 'live'})[0], 400)
        self.assertEqual(self.fetch('/control/external:crm-event', data=good)[0], 404)
        status, _, headers = self.fetch('/control/customer-create', data=good)
        self.assertEqual(status, 303)
        self.assertRegex(headers['Location'], r'^/customers/[a-f0-9]{16}\?ok=customer$')

    def test_errors_render_escaped_in_place_and_successes_redirect_with_fixed_keys(self):
        status, body, _ = self.fetch('/control/demo-create', data={'csrf': self.csrf(), 'back': '/customers/new-demo',
                                                                   'company': '<script>x</script>', 'template': 'missing'})
        self.assertEqual(status, 409)
        self.assertIn('Choose an active template', body)
        self.assertNotIn('<script>x', body)
        status, body, _ = self.fetch('/?ok=<script>alert(1)</script>')
        self.assertEqual(status, 200)
        self.assertNotIn('alert(1)', body)
        status, _, headers = self.fetch('/control/demo-create', data={
            'csrf': self.csrf(), 'back': '/customers/new-demo', 'company': 'Northwind Glass', 'template': 'reference-crm',
            'branding.color': '#2A6F4E', 'module.pipeline': 'on', 'gate': 'on', 'sample_data': 'on'})
        self.assertEqual(status, 303)
        customer = headers['Location'].split('/')[2].split('?')[0]
        page = self.fetch(f'/customers/{customer}')[1]
        self.assertIn('northwind-glass.demo.vlyntro.com', page)
        instance = self.h.request('customer', customer=customer)['customer']['instances'][0]['id']
        status, body, headers = self.fetch('/control/reveal', data={'csrf': self.csrf(), 'back': f'/customers/{customer}', 'instance': instance})
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        password = self.h.request('reveal', instance=instance)['password']
        self.assertIn(password, body)
        self.assertNotIn(password, headers.get('Location', ''))

    def test_a_failed_form_keeps_what_was_typed_and_announces_the_error(self):
        status, body, _ = self.fetch('/control/register', data={'csrf': self.csrf(), 'back': '/servers/new/existing', 'host': 'Northwind Prod',
                                                                'label': 'Northwind production', 'location': 'Seattle'})
        self.assertEqual(status, 409)
        self.assertIn('<title>Error: Connect an existing server', body)
        self.assertIn('role="alert"', body)
        self.assertIn('Server ID may only use lowercase letters, digits and hyphens', body)
        self.assertIn('value="Northwind production"', body)
        self.assertIn('value="Seattle"', body)
        self.assertIn('autocapitalize="none"', body)
        status, body, _ = self.fetch('/control/demo-create', data={'csrf': self.csrf(), 'back': '/customers/new-demo', 'company': 'Harbor Point',
                                                                   'email': 'not-an-email', 'template': 'reference-crm', 'slug': 'harbor'})
        self.assertEqual(status, 409)
        self.assertIn('value="Harbor Point"', body)
        self.assertIn('value="harbor"', body)
        self.assertEqual(self.h.request('customers')['customers'], [], 'a failed demo must not leave a customer behind')

    def mock_providers(self):
        import provider_mocks
        mocks = {key: factory() for key, factory in provider_mocks.MOCKS.items()}
        self.h.executor.provider_transport = lambda provider: mocks[provider]
        self.h.executor.provider_poll = (2, 0)
        return mocks, provider_mocks.TOKEN

    def test_a_rejected_provider_token_is_never_echoed(self):
        self.mock_providers()
        secret = 'wrong-but-secret-token-1234'
        status, body, _ = self.fetch('/control/provider-connect', data={'csrf': self.csrf(), 'back': '/settings', 'provider': 'hetzner',
                                                                        'label': 'Main', 'token': secret})
        self.assertEqual(status, 409)
        self.assertIn('rejected the token', body)
        self.assertNotIn(secret, body)

    def test_buying_a_server_through_the_console(self):
        mocks, token = self.mock_providers()
        status, _, headers = self.fetch('/control/provider-connect', data={'csrf': self.csrf(), 'back': '/settings', 'provider': 'hetzner',
                                                                           'label': 'Main', 'token': token})
        self.assertEqual((303, '/settings?ok=connected'), (status, headers['Location']))
        settings = self.fetch('/settings')[1]
        self.assertIn('Main', settings)
        self.assertNotIn(token, settings)
        self.assertNotIn(token, self.fetch('/settings', VIEW)[1])
        self.fetch('/control/spending-settings', data={'csrf': self.csrf(), 'back': '/settings', 'monthly_limit': '30', 'server_limit': '10',
                                                       'purchasing': 'enabled', 'confirmation': 'ENABLE PURCHASES'})
        page = self.fetch('/servers/new/buy?region=fsn1')[1]
        self.assertIn('cx22', page)
        self.assertIn('€4.51', page)
        self.assertNotIn('cax11', page)
        status, body, headers = self.fetch('/control/provision-quote', data={
            'csrf': self.csrf(), 'back': '/servers/new/buy', 'connection': self.h.request('providers')['connections'][0]['id'],
            'host': 'northwind-prod', 'label': 'Northwind', 'region': 'fsn1', 'plan': 'cx22', 'image': 'ubuntu-24.04',
            'environment': 'production', 'customer': ''})
        self.assertEqual(status, 303, body[:300])
        purchase = headers['Location'].split('?')[0]
        self.assertIn('switched off for this installation', self.fetch(purchase)[1])
        self.assertNotIn('action="/control/provision-approve"', self.fetch(purchase, VIEW)[1])
        with patch.dict(os.environ, {'PROVIDER_PURCHASES': 'enabled'}):
            page = self.fetch(purchase)[1]
            self.assertIn('action="/control/provision-approve"', page)
            self.assertIn('APPROVE 4.51 EUR/MONTH northwind-prod', page)
            status, _, _ = self.fetch('/control/provision-approve', data={'csrf': self.csrf(), 'back': purchase,
                                                                          'provision': purchase.rsplit('/', 1)[1],
                                                                          'confirmation': 'APPROVE 4.51 EUR/MONTH northwind-prod'})
            self.assertEqual(status, 303)
            self.h.executor.run_job()
        self.assertEqual(1, len(mocks['hetzner'].posts('/v1/servers')))
        self.assertIn('Open server', self.fetch(purchase)[1])
        server = self.fetch('/servers/northwind-prod')[1]
        self.assertIn('Review bootstrap', server)
        self.assertNotIn('Fetch host key', server)
        self.assertNotIn('Ownership and cost', server)
        self.assertIn('Ownership and cost', self.fetch('/servers/northwind-prod/settings')[1])

    def test_navigation_has_the_eight_sections(self):
        body = self.fetch('/')[1]
        rail = body.split('<nav class="rail-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertEqual(['Overview', 'Servers', 'Applications', 'Customers', 'Deployments', 'Backups', 'Activity', 'Settings'],
                         [part.split('>', 1)[1].split('<', 1)[0] for part in rail.split('<a ')[1:]])
        self.assertIn('href="/activity" aria-current=page', self.fetch('/audit')[1])
        self.assertIn('href="/servers" aria-current=page', self.fetch('/resources')[1])

    def test_detail_pages_have_real_tabs_breadcrumbs_and_search(self):
        for path, current in (('/servers/vlyntro-core-01', 'Overview'), ('/servers/vlyntro-core-01/metrics', 'Metrics'),
                              ('/servers/vlyntro-core-01/settings', 'Settings')):
            for email in (OP, VIEW):
                with self.subTest(path, email=email):
                    status, body, _ = self.fetch(path, email)
                    self.assertEqual(status, 200)
                    tabs = body.split('<nav class="tabbar"', 1)[1].split('</nav>', 1)[0]
                    self.assertIn(f'aria-current=page>{current}</a>', tabs)
                    self.assertIn('<nav class="breadcrumbs" aria-label="Breadcrumb">', body)
        for path in ('/servers/vlyntro-core-01/overview', '/servers/vlyntro-core-01/nope', '/servers/vlyntro-core-01/settings/x'):
            with self.subTest(path):
                self.assertEqual(self.fetch(path)[0], 404)
        settings = self.fetch('/servers/vlyntro-core-01/settings')[1]
        self.assertIn('action="/control/server-maintenance"', settings)
        self.assertIn('name="back" value="/servers/vlyntro-core-01/settings"', settings)
        self.assertNotIn('action="/control/server-maintenance"', self.fetch('/servers/vlyntro-core-01')[1])
        self.assertNotIn('action="/control/server-maintenance"', self.fetch('/servers/vlyntro-core-01/settings', VIEW)[1])
        status, _, headers = self.fetch('/control/server-maintenance', data={
            'csrf': self.csrf(), 'back': '/servers/vlyntro-core-01/settings', 'host': 'vlyntro-core-01', 'state': 'on', 'reason': 'Disk swap'})
        self.assertEqual((303, '/servers/vlyntro-core-01/settings?ok=saved'), (status, headers['Location']))
        status, _, headers = self.fetch('/control/server-maintenance', data={
            'csrf': self.csrf(), 'back': '/servers/other-host/settings', 'host': 'vlyntro-core-01', 'state': 'off'})
        self.assertEqual((303, '/servers/vlyntro-core-01?ok=saved'), (status, headers['Location']))
        status, _, headers = self.fetch('/control/customer-create', data={'csrf': self.csrf(), 'back': '/customers', 'company': 'Northwind Glass'})
        customer = headers['Location'].split('/')[2].split('?')[0]
        for tab in ('', '/activity', '/settings'):
            with self.subTest(tab):
                self.assertEqual(self.fetch(f'/customers/{customer}{tab}')[0], 200)
        self.assertEqual(self.fetch(f'/customers/{customer}/billing')[0], 404)
        found = self.fetch('/search?q=northwind')[1]
        self.assertIn(f'href="/customers/{customer}"', found)
        self.assertIn('value="northwind"', found)
        self.assertIn('href="/servers/vlyntro-core-01"', self.fetch('/search?q=CORE-01', VIEW)[1])
        status, body, _ = self.fetch('/search?q=%3Cscript%3Ex%3C%2Fscript%3E')
        self.assertEqual(status, 200)
        self.assertNotIn('<script>x', body)
        self.assertIn('Nothing found', body)
        self.assertEqual(self.fetch('/search')[0], 200)

    def test_overview_and_applications_show_usage_and_uptime(self):
        for email in (OP, VIEW):
            body = self.fetch('/', email)[1]
            self.assertIn('Fleet usage', body)
            self.assertIn('Health, last 30 days', body)
            self.assertIn('id="fleet-cpu"', body)
            self.assertIn('class="uptime"', body)
            self.assertIn('href="/servers/vlyntro-core-01/metrics"', body)
        self.assertIn('<a href="?range=7d#usage" aria-current=true>7 days</a>', self.fetch('/?range=7d')[1])
        self.assertIn('<a href="?range=24h#usage" aria-current=true>24 hours</a>', self.fetch('/?range=1y')[1])
        self.assertIn('Uptime', self.fetch('/servers/vlyntro-core-01')[1])
        status, _, headers = self.fetch('/control/demo-create', data={'csrf': self.csrf(), 'back': '/customers/new-demo',
                                                                      'company': 'Northwind Glass', 'template': 'reference-crm'})
        self.assertEqual(status, 303)
        app = self.h.request('apps')['apps'][0]
        path = f'/applications/{app["id"]}/metrics'
        status, body, _ = self.fetch(path, VIEW)
        self.assertEqual(status, 200)
        self.assertIn('No samples in this range yet', body)
        self.assertIn('aria-current=page>Metrics</a>', body)
        self.h.executor.fleet.metrics.record(app['server'], int(time.time()), [('p:' + app['project'], 'cpu', 7.5),
                                                                                ('p:' + app['project'], 'mem', 150 * 2 ** 20)])
        body = self.fetch(path)[1]
        self.assertIn('id="app-cpu"', body)
        self.assertIn('id="app-mem"', body)
        body = self.fetch(path + '?range=30d')[1]  # Longer ranges read rollups, which do not hold this minute yet.
        self.assertIn('<a href="?range=30d" aria-current=true>30 days</a>', body)
        self.assertIn('No samples in this range yet', body)
        self.assertIn('running, last 30 days', self.fetch(f'/applications/{app["id"]}')[1])
        self.assertIn(f'href="/applications/{app["id"]}/metrics"', self.fetch('/applications')[1])

    def test_row_menus_offer_actions_by_role(self):
        servers = self.fetch('/servers')[1]
        self.assertIn('<details class="row-menu"><summary><span class="sr-only">Actions for', servers)
        self.assertIn('href="/servers/vlyntro-core-01/settings"', servers)
        import pages
        row = {'server': 'alpha-vps', 'project': 'crm-alpha'}
        self.assertIn('action="/control/backup-now"', pages.backup_menu(row, 'Alpha', 'csrf', True))
        viewer = pages.backup_menu(row, 'Alpha', 'csrf', False)
        self.assertNotIn('/control/', viewer)
        self.assertNotIn('<li></li>', viewer)

    def test_server_ids_used_by_routes_are_reserved(self):
        for host in ('new', 'purchases'):
            with self.assertRaisesRegex(Exception, 'reserved'):
                self.h.request('register', host=host, label='x', environment='development')

    def test_template_choice_is_its_own_step_and_promotion_needs_a_ready_server(self):
        other = reference()
        other.update(name='harbor-crm', title='Harbor CRM')
        self.h.request('template-register', manifest=json.dumps(other))
        body = self.fetch('/customers/new-demo')[1]
        self.assertIn('Which CRM?', body)
        self.assertIn('href="/customers/new-demo?template=harbor-crm"', body)
        body = self.fetch('/customers/new-demo?template=harbor-crm')[1]
        self.assertIn('name="template" value="harbor-crm"', body)
        self.assertIn('Choose another CRM', body)
        status, _, headers = self.fetch('/control/demo-create', data={
            'csrf': self.csrf(), 'back': '/customers/new-demo', 'company': 'Northwind Glass', 'template': 'reference-crm'})
        self.assertEqual(status, 303)
        customer = headers['Location'].split('/')[2].split('?')[0]
        with self.h.executor.store.connection() as db:
            db.execute("UPDATE instances SET status='active' WHERE customer=?", (customer,))
        body = self.fetch(f'/customers/{customer}')[1]
        self.assertIn('Pause or reset the login', body)
        self.assertNotIn('http-equiv="refresh"', body)
        self.h.executor.fleet.servers = lambda: []
        body = self.fetch(f'/customers/{customer}')[1]
        self.assertIn('No production server is ready', body)
        self.assertNotIn('action="/control/promotion-start"', body)


if __name__ == '__main__':
    unittest.main()
