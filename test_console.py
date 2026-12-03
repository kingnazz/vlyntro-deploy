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
from test_arcarchive_intake import details as native_details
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
        self.assertIn('Ownership and cost', server)

    def test_native_arcarchive_registration_is_operator_only_and_never_bootstraps(self):
        registration = {'host': 'archive-pilot', 'label': 'Archive pilot', 'environment': 'isolated',
                        'address': '93.184.216.34', 'attachment_mode': 'arcarchive-native',
                        'back': '/servers/new/existing'}
        self.assertNotIn('ArcArchive appliance (register only)', self.fetch('/servers/new/existing', VIEW)[1])
        self.assertIn('ArcArchive appliance (register only)', self.fetch('/servers/new/existing')[1])
        self.assertEqual(self.fetch('/control/register', VIEW,
            data={**registration, 'csrf': self.csrf(VIEW)})[0], 403)
        with patch('onboarding.keypair') as keypair, patch('onboarding.ssh_session') as ssh:
            status, _, headers = self.fetch('/control/register', data={**registration, 'csrf': self.csrf()})
            self.assertEqual(status, 303)
            self.assertIn('native-registered', headers['Location'])
            content = self.fetch(headers['Location'])[1]
            self.assertIn('Registered only.', content)
            self.assertNotIn('Review bootstrap', content)
            self.assertNotIn('Create bootstrap key', content)
            for route, fields in (
                ('onboard-begin', {'server': 'archive-pilot'}),
                ('enroll-code', {'server': 'archive-pilot'}),
                ('review', {'server': 'controller', 'project': 'archive-pilot', 'action': 'bootstrap'}),
            ):
                with self.subTest(route=route):
                    self.assertEqual(self.fetch('/control/' + route, data={**fields,
                        'csrf': self.csrf(), 'back': '/servers/archive-pilot'})[0], 409)
            keypair.assert_not_called()
            ssh.assert_not_called()

    def test_native_arcarchive_intake_is_private_and_does_not_advance_setup(self):
        self.h.request('register', host='archive-pilot', label='Registered server',
                       environment='isolated', address='93.184.216.34', attachment_mode='arcarchive-native')
        page = '/servers/archive-pilot'
        route = '/control/arcarchive-intake-save'
        form = {**native_details(company='Pilot & Example <Company>'), 'csrf': self.csrf(), 'back': page}
        self.assertIn(f'action="{route}"', self.fetch(page)[1])
        self.assertNotIn(f'action="{route}"', self.fetch(page, VIEW)[1])
        self.assertEqual(self.fetch(route, data=form, origin='https://not-the-dashboard.example')[0], 403)
        self.assertEqual(self.fetch(route, data={**form, 'csrf': 'invalid'})[0], 403)
        self.assertEqual(self.fetch(route, VIEW, data={**form, 'csrf': self.csrf(VIEW)})[0], 403)
        self.assertEqual(self.fetch(route, data={**form, 'private_key': 'forbidden'})[0], 400)
        with patch('onboarding.ssh_session') as ssh:
            status, body, headers = self.fetch(route, data=form)
            ssh.assert_not_called()
        self.assertEqual(status, 303, body[:300])
        self.assertIn('arcarchive-intake-saved', headers['Location'])
        operator_body = self.fetch(page)[1]
        self.assertIn('administrator@example.com', operator_body)
        self.assertIn('Pilot &amp; Example &lt;Company&gt;', operator_body)
        self.assertIn('Registered only.', operator_body)
        self.assertIn('Host not verified', self.fetch('/servers', VIEW)[1])
        for path in (page, '/servers', '/activity'):
            viewer_body = self.fetch(path, VIEW)[1]
            self.assertNotIn('administrator@example.com', viewer_body)
            self.assertNotIn('archive.example.com', viewer_body)
            self.assertNotIn('Pilot &amp; Example', viewer_body)

    def test_navigation_has_the_eight_sections(self):
        body = self.fetch('/')[1]
        rail = body.split('<nav class="rail-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertEqual(['Overview', 'Servers', 'Applications', 'Customers', 'Deployments', 'Backups', 'Activity', 'Settings'],
                         [part.split('>', 1)[1].split('<', 1)[0] for part in rail.split('<a ')[1:]])
        self.assertIn('href="/activity" aria-current=page', self.fetch('/audit')[1])
        self.assertIn('href="/servers" aria-current=page', self.fetch('/resources')[1])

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
