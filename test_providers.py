"""Provider adapters against the documented API shapes, and sealed provider connections."""
import json
import unittest

import provider_mocks
import providers
import testkit
from control import ControlError


class AdapterContractTests(unittest.TestCase):
    def adapter(self, key):
        mock = provider_mocks.MOCKS[key]()
        return providers.adapter(key, provider_mocks.TOKEN, mock), mock

    def test_hetzner_catalog_prices_per_location_and_offers_only_x86_ubuntu(self):
        adapter, _ = self.adapter('hetzner')
        catalog = adapter.catalog()
        self.assertEqual('EUR', catalog['currency'])
        self.assertEqual({'hil', 'fsn1'}, {region['id'] for region in catalog['regions']})
        plans = {plan['id']: plan for plan in catalog['plans']}
        self.assertNotIn('cax11', plans)  # ARM: the agent bundle and bootstrap target x86 Ubuntu
        self.assertEqual('4.51', plans['cx22']['prices']['hil'])
        self.assertEqual(['ubuntu-24.04'], [image['id'] for image in catalog['images']])

    def test_digitalocean_catalog_uses_size_prices_and_available_regions(self):
        adapter, _ = self.adapter('digitalocean')
        catalog = adapter.catalog()
        self.assertEqual('USD', catalog['currency'])
        self.assertEqual(['sfo3'], [region['id'] for region in catalog['regions']])
        self.assertEqual({'sfo3': '24.00'}, catalog['plans'][0]['prices'])
        self.assertEqual(4.0, catalog['plans'][0]['memory_gb'])
        self.assertEqual(['ubuntu-24-04-x64'], [image['id'] for image in catalog['images']])

    def test_create_find_and_power_on_both_creating_providers(self):
        for key in ('hetzner', 'digitalocean'):
            with self.subTest(provider=key):
                adapter, mock = self.adapter(key)
                key_id = adapter.ensure_ssh_key('vlyntro-bootstrap-a', 'ssh-ed25519 AAAAkey vlyntro')
                self.assertEqual(key_id, adapter.ensure_ssh_key('vlyntro-bootstrap-a', 'ssh-ed25519 AAAAkey vlyntro'))
                region = 'hil' if key == 'hetzner' else 'sfo3'
                plan = 'cx22' if key == 'hetzner' else 's-2vcpu-4gb'
                image = 'ubuntu-24.04' if key == 'hetzner' else 'ubuntu-24-04-x64'
                created = adapter.create('northwind-prod', region, plan, image, key_id, '#cloud-config\n', 'a' * 16)
                self.assertEqual('a' * 16, created['marker'])
                found = adapter.find('a' * 16)
                self.assertEqual([created['id']], [item['id'] for item in found])
                self.assertEqual([], adapter.find('b' * 16))
                self.assertTrue(adapter.server(created['id'])['address'])
                adapter.power(created['id'], 'reboot')
                self.assertEqual(1, len(mock.posts(mock.BASE + ('/servers' if key == 'hetzner' else '/droplets'))))

    def test_hetzner_refuses_a_second_server_with_the_same_name(self):
        adapter, _ = self.adapter('hetzner')
        adapter.create('northwind-prod', 'hil', 'cx22', 'ubuntu-24.04', '1', '', 'a' * 16)
        with self.assertRaises(providers.ProviderError) as caught:
            adapter.create('northwind-prod', 'hil', 'cx22', 'ubuntu-24.04', '1', '', 'b' * 16)
        self.assertEqual('uniqueness_error', caught.exception.code)

    def test_ssd_nodes_discovers_and_power_cycles_but_cannot_create(self):
        adapter, mock = self.adapter('ssdnodes')
        [found] = adapter.servers()
        self.assertEqual(('1234', 'vlyntro-core-01', '2027-01-04'), (found['id'], found['name'], found['renewal_date']))
        detail = adapter.server('1234')
        self.assertEqual('162.35.14.137', detail['address'])
        adapter.power('1234', 'reboot')
        self.assertEqual('/servers/1234/action/restart', mock.calls[-1][1])
        for call in (lambda: adapter.catalog(), lambda: adapter.ensure_ssh_key('k', 'ssh-ed25519 A'),
                     lambda: adapter.create('x', 'r', 'p', 'i', '1', '', 'a' * 16), lambda: adapter.find('a' * 16)):
            with self.assertRaises(ControlError):
                call()
        self.assertFalse(any(method == 'POST' and path == '/servers' for method, path, _, _ in mock.calls))

    def test_lost_answer_to_a_create_is_unknown_and_a_lost_read_is_not(self):
        adapter, mock = self.adapter('hetzner')
        mock.fail[('POST', '/v1/servers')] = 'lost'
        with self.assertRaises(providers.OutcomeUnknown):
            adapter.create('northwind-prod', 'hil', 'cx22', 'ubuntu-24.04', '1', '', 'a' * 16)
        self.assertEqual(1, len(mock.servers))  # The provider did create it.
        mock.fail = {('GET', '/v1/servers'): 'lost-before'}
        with self.assertRaises(providers.ProviderError) as caught:
            adapter.servers()
        self.assertNotIsInstance(caught.exception, providers.OutcomeUnknown)

    def test_server_error_to_a_create_is_unknown_and_a_refusal_is_definite(self):
        adapter, mock = self.adapter('digitalocean')
        mock.fail[('POST', '/v2/droplets')] = 503
        with self.assertRaises(providers.OutcomeUnknown):
            adapter.create('a', 'sfo3', 's-2vcpu-4gb', 'ubuntu-24-04-x64', '1', '', 'a' * 16)
        mock.fail = {}
        bad = providers.adapter('digitalocean', 'wrong-token-000000', mock)
        with self.assertRaises(providers.ProviderError) as caught:
            bad.servers()
        self.assertEqual(401, caught.exception.status)

    def test_only_documented_base_urls_and_fixed_paths_are_used(self):
        for key in ('hetzner', 'digitalocean', 'ssdnodes'):
            adapter, mock = self.adapter(key)
            seen = []
            adapter.transport = lambda method, url, token, body=None, inner=mock: (seen.append(url), inner(method, url, token, body))[1]
            adapter.servers()
            self.assertTrue(all(url.startswith(providers.ADAPTERS[key].base + '/') for url in seen), seen)
            with self.assertRaises(ControlError):
                adapter.server('1/../../account')

    def test_cloud_init_pins_the_generated_host_key(self):
        text = providers.cloud_init('-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n',
                                    'ssh-ed25519 AAAAhost')
        self.assertTrue(text.startswith('#cloud-config\n'))
        self.assertIn('ssh_deletekeys: true', text)
        self.assertIn('ssh_genkeytypes: []', text)
        self.assertIn('      -----BEGIN OPENSSH PRIVATE KEY-----', text)
        with self.assertRaises(ControlError):
            providers.cloud_init('nope', 'ssh-rsa AAAA')


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.h = testkit.harness(self)
        self.mocks = {key: factory() for key, factory in provider_mocks.MOCKS.items()}
        self.h.executor.provider_transport = lambda provider: self.mocks[provider]

    def test_token_is_checked_sealed_and_never_returned(self):
        made = self.h.request('provider-connect', provider='hetzner', label='Hetzner main', token=provider_mocks.TOKEN)
        view = self.h.request('providers')
        self.assertNotIn(provider_mocks.TOKEN, json.dumps(view))
        self.assertNotIn(provider_mocks.TOKEN, json.dumps(self.h.request('providers', auth=testkit.VIEW)))
        with self.h.executor.store.connection() as db:
            stored = db.execute('SELECT secret FROM provider_connections').fetchone()[0]
            journal = json.dumps([dict(row) for row in db.execute('SELECT * FROM journal')])
        self.assertNotIn(provider_mocks.TOKEN, stored)
        self.assertNotIn(provider_mocks.TOKEN, journal)
        [row] = view['connections']
        self.assertEqual((made['connection'], 'connected', 'EUR'), (row['id'], row['status'], row['catalog']['currency']))
        self.assertNotIn('secret', row)

    def test_rejected_token_is_not_saved(self):
        with self.assertRaises(ControlError):
            self.h.request('provider-connect', provider='digitalocean', token='not-the-right-token-1')
        self.assertEqual([], self.h.request('providers')['connections'])

    def test_viewers_cannot_connect_or_see_discovery_details(self):
        with self.assertRaises(ControlError):
            self.h.request('provider-connect', auth=testkit.VIEW, provider='hetzner', token=provider_mocks.TOKEN)
        self.h.request('provider-connect', provider='ssdnodes', token=provider_mocks.TOKEN)
        [row] = self.h.request('providers', auth=testkit.VIEW)['connections']
        self.assertEqual([{'name': 'vlyntro-core-01', 'status': 'active'}], row['discovered'])

    def test_refresh_failure_is_recorded_and_disconnect_needs_the_phrase(self):
        made = self.h.request('provider-connect', provider='ssdnodes', label='SSD', token=provider_mocks.TOKEN)
        self.mocks['ssdnodes'].token = 'rotated-elsewhere-000'
        with self.assertRaises(ControlError):
            self.h.request('provider-refresh', connection=made['connection'])
        self.assertEqual('rejected', self.h.request('providers')['connections'][0]['status'])
        with self.assertRaises(ControlError):
            self.h.request('provider-disconnect', connection=made['connection'], confirmation='yes')
        self.h.request('provider-disconnect', connection=made['connection'], confirmation='DISCONNECT SSD')
        self.assertEqual([], self.h.request('providers')['connections'])

    def test_unsupported_provider_is_refused(self):
        with self.assertRaises(ControlError):
            self.h.request('provider-connect', provider='aws', token=provider_mocks.TOKEN)


if __name__ == '__main__':
    unittest.main()
