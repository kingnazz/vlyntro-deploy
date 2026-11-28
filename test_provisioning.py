"""Buying servers: spending approval, budgets, duplicate-purchase prevention and pinned onboarding. Mocks only."""
import json
import os
import unittest
from unittest import mock

import onboarding
import provider_mocks
import testkit
from control import ControlError

ENABLED = {'PROVIDER_PURCHASES': 'enabled'}


class ProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.h = testkit.harness(self)
        self.mocks = {key: factory() for key, factory in provider_mocks.MOCKS.items()}
        self.h.executor.provider_transport = lambda provider: self.mocks[provider]
        self.h.executor.provider_poll = (3, 0)
        self.hetzner = self.h.request('provider-connect', provider='hetzner', token=provider_mocks.TOKEN)['connection']
        environment = mock.patch.dict(os.environ, ENABLED)
        environment.start()
        self.addCleanup(environment.stop)

    def limits(self, monthly='50', server='20', purchasing='enabled'):
        self.h.request('spending-settings', monthly_limit=monthly, server_limit=server, purchasing=purchasing,
                       confirmation='ENABLE PURCHASES')

    def quote(self, host='northwind-prod', plan='cx22', **extra):
        return self.h.request('provision-quote', connection=self.hetzner, host=host, label='Northwind', region='hil', plan=plan,
                              image='ubuntu-24.04', environment='production', **extra)

    def buy(self, host='northwind-prod', **extra):
        made = self.quote(host, **extra)
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.assertTrue(self.h.executor.run_job())
        return made

    def provision(self, provision_id):
        return next(row for row in self.h.request('provisions')['provisions'] if row['id'] == provision_id)

    def creates(self):
        return self.mocks['hetzner'].posts('/v1/servers')

    def last_job(self):
        return self.h.request('overview')['jobs'][0]

    # Spending approval ---------------------------------------------------------

    def test_nothing_can_be_quoted_without_limits(self):
        with self.assertRaisesRegex(ControlError, 'monthly limit'):
            self.quote()

    def test_enabling_purchases_needs_its_own_phrase(self):
        with self.assertRaisesRegex(ControlError, 'ENABLE PURCHASES'):
            self.h.request('spending-settings', monthly_limit='50', server_limit='20', purchasing='enabled')
        self.assertEqual('disabled', self.h.request('provisions')['spending']['purchasing'])

    def test_approval_must_type_the_amount(self):
        self.limits()
        made = self.quote()
        self.assertEqual('APPROVE 4.51 EUR/MONTH northwind-prod', made['phrase'])
        for wrong in ('APPROVE northwind-prod', 'APPROVE 4.50 EUR/MONTH northwind-prod', ''):
            with self.assertRaises(ControlError):
                self.h.request('provision-approve', provision=made['provision'], confirmation=wrong)
        self.assertEqual('awaiting approval', self.provision(made['provision'])['status'])
        self.assertEqual([], self.creates())

    def test_console_switch_and_controller_environment_are_both_required(self):
        self.limits(purchasing='disabled')
        made = self.quote()
        with self.assertRaisesRegex(ControlError, 'turned off'):
            self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.limits()
        with mock.patch.dict(os.environ, {'PROVIDER_PURCHASES': ''}):
            with self.assertRaisesRegex(ControlError, 'PROVIDER_PURCHASES'):
                self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        # Switched off between approval and execution: the job refuses and buys nothing.
        with mock.patch.dict(os.environ, {'PROVIDER_PURCHASES': ''}):
            self.h.executor.run_job()
        self.assertEqual('failed', self.last_job()['status'])
        self.assertEqual([], self.creates())

    def test_per_server_and_monthly_limits(self):
        self.limits(monthly='10', server='8')
        with self.assertRaisesRegex(ControlError, 'per-server limit'):
            self.quote(plan='cx42')
        self.buy('first-01', plan='cx32')  # 7.73 committed
        with self.assertRaisesRegex(ControlError, 'above the limit of 10.00'):
            self.quote('second-01')
        self.assertEqual({'EUR': '7.73'}, self.h.request('provisions')['committed'])

    def test_cancelled_quote_frees_the_budget(self):
        self.limits(monthly='5', server='5')
        made = self.quote()
        self.h.request('provision-cancel', provision=made['provision'])
        self.assertEqual('cancelled', self.provision(made['provision'])['status'])
        self.quote()

    def test_price_change_after_approval_buys_nothing(self):
        self.limits()
        made = self.quote()
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.mocks['hetzner'].prices['cx22'] = '5.99'
        self.h.request('provider-refresh', connection=self.hetzner)
        self.h.executor.run_job()
        self.assertEqual('failed', self.provision(made['provision'])['status'])
        self.assertEqual([], self.creates())

    def test_viewers_cannot_quote_approve_or_change_limits(self):
        self.limits()
        made = self.quote()
        for route, fields in (('provision-quote', {'connection': self.hetzner}), ('spending-settings', {'monthly_limit': '1'}),
                              ('provision-approve', {'provision': made['provision'], 'confirmation': made['phrase']})):
            with self.assertRaisesRegex(ControlError, 'Operator role'):
                self.h.request(route, auth=testkit.VIEW, **fields)

    def test_provider_without_create_is_refused(self):
        self.limits()
        ssd = self.h.request('provider-connect', provider='ssdnodes', token=provider_mocks.TOKEN)['connection']
        with self.assertRaisesRegex(ControlError, 'cannot create servers'):
            self.h.request('provision-quote', connection=ssd, host='x-01', region='r', plan='p', image='i', environment='production')

    # The purchase ----------------------------------------------------------------

    def test_purchase_registers_and_pins_the_host_key_before_boot(self):
        self.limits()
        made = self.buy()
        row = self.provision(made['provision'])
        self.assertEqual(('created', '203.0.113.10'), (row['status'], row['address']))
        [create] = self.creates()
        body = create[3]
        self.assertEqual({'vlyntro-intent': made['provision'], 'managed-by': 'vlyntro-deploy'}, body['labels'])
        self.assertEqual(['northwind-prod', 'cx22', 'hil'], [body['name'], body['server_type'], body['location']])
        self.assertNotIn('BEGIN OPENSSH PRIVATE KEY', json.dumps(self.h.request('provisions')))
        server = next(item for item in self.h.request('fleet')['servers'] if item['host'] == 'northwind-prod')
        self.assertEqual(('203.0.113.10', 'production', 'Hetzner Cloud'), (server['address'], server['environment'], server['provider']))
        [record] = self.h.request('onboarding')['onboarding']
        self.assertEqual(('ready to bootstrap', 'provider'), (record['status'], record['method']))
        host_public = next(line for line in body['user_data'].splitlines() if 'ed25519_public' in line).split(': ', 1)[1]
        self.assertEqual(onboarding.fingerprint('203.0.113.10 ' + host_public), record['host_key'])
        # The provider received the onboarding key, not a key Deploy keeps.
        [key] = self.mocks['hetzner'].keys.values()
        self.assertEqual(record['public_key'], key['public_key'])

    def test_lost_answer_is_held_for_review_and_never_bought_twice(self):
        self.limits()
        self.mocks['hetzner'].fail[('POST', '/v1/servers')] = 'lost'
        made = self.buy()
        self.assertEqual('needs review', self.last_job()['status'])
        self.assertEqual('uncertain', self.provision(made['provision'])['status'])
        self.mocks['hetzner'].fail = {}
        # Neither the approval nor a new job can start a second purchase.
        with self.assertRaises(ControlError):
            self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        with self.assertRaisesRegex(ControlError, 'already'):
            self.quote()
        self.h.request('acknowledge', id=self.last_job()['id'])
        self.assertEqual({'status': 'created'}, self.h.request('provision-check', provision=made['provision']))
        self.assertEqual(1, len(self.creates()))
        self.assertEqual('ready to bootstrap', self.h.request('onboarding')['onboarding'][0]['status'])

    def test_interrupted_worker_after_creating_does_not_retry(self):
        self.limits()
        made = self.quote()
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        with self.h.executor.store.connection(write=True) as db:  # The worker stopped right after committing 'creating'.
            db.execute("UPDATE provisions SET status='creating' WHERE id=?", (made['provision'],))
        self.h.executor.run_job()
        self.assertEqual('failed', self.last_job()['status'])
        self.assertEqual([], self.creates())
        self.assertEqual({'status': 'failed'}, self.h.request('provision-check', provision=made['provision']))
        self.assertEqual([], self.creates())
        self.quote()  # A failed intent no longer blocks a fresh quote for the name.

    def test_failed_purchase_leaves_a_registration_a_new_quote_can_reuse(self):
        self.limits()
        self.mocks['hetzner'].fail[('POST', '/v1/servers')] = 422
        made = self.buy()
        self.assertEqual('failed', self.provision(made['provision'])['status'])
        self.assertTrue(any(item['host'] == 'northwind-prod' for item in self.h.request('fleet')['servers']))
        self.mocks['hetzner'].fail = {}
        again = self.buy()
        self.assertEqual('created', self.provision(again['provision'])['status'])
        self.assertEqual(2, len(self.creates()))  # The refused attempt and the new one; the provider holds one server.
        self.assertEqual(1, len(self.mocks['hetzner'].servers))

    def test_existing_server_for_the_intent_is_adopted_not_bought(self):
        self.limits()
        made = self.quote()
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.mocks['hetzner'].servers[1] = {'id': 1, 'name': 'northwind-prod', 'labels': {'vlyntro-intent': made['provision']},
                                            'public_net': {'ipv4': {'ip': '203.0.113.99'}}}
        self.h.executor.run_job()
        self.assertEqual([], self.creates())
        self.assertEqual('203.0.113.99', self.provision(made['provision'])['address'])

    def test_name_already_in_the_provider_account_is_refused(self):
        self.limits()
        self.mocks['hetzner'].servers[1] = {'id': 1, 'name': 'northwind-prod', 'labels': {}, 'public_net': {}}
        self.h.request('provider-refresh', connection=self.hetzner)
        with self.assertRaisesRegex(ControlError, 'already exists in this provider account'):
            self.quote()
        # Created in the console after the last refresh: Hetzner's own uniqueness check stops the purchase.
        self.mocks['hetzner'].servers.clear()
        self.h.request('provider-refresh', connection=self.hetzner)
        made = self.quote()
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.mocks['hetzner'].servers[2] = {'id': 2, 'name': 'northwind-prod', 'labels': {}, 'public_net': {}}
        self.h.executor.run_job()
        row = self.provision(made['provision'])
        self.assertEqual('failed', row['status'])
        self.assertIn('already exists', row['detail'])

    def test_registered_server_id_cannot_be_bought(self):
        self.limits()
        self.h.request('register', host='northwind-prod', label='N', environment='production')
        with self.assertRaisesRegex(ControlError, 'already registered'):
            self.quote()

    def test_digitalocean_waits_for_the_public_address(self):
        self.limits(monthly='100', server='30')
        do = self.h.request('provider-connect', provider='digitalocean', token=provider_mocks.TOKEN)['connection']
        self.h.request('spending-settings', monthly_limit='100')
        made = self.h.request('provision-quote', connection=do, host='acme-prod', region='sfo3', plan='s-2vcpu-4gb',
                              image='ubuntu-24-04-x64', environment='development')
        self.assertEqual('APPROVE 24.00 USD/MONTH acme-prod', made['phrase'])
        self.h.request('provision-approve', provision=made['provision'], confirmation=made['phrase'])
        self.h.executor.run_job()
        self.assertEqual('198.51.100.20', self.provision(made['provision'])['address'])
        tags = self.mocks['digitalocean'].posts('/v2/droplets')[0][3]['tags']
        self.assertIn('vlyntro-intent:' + made['provision'], tags)


class HostKeyStepTests(unittest.TestCase):
    def test_hostkeys_step_is_valid_but_not_a_default(self):
        self.assertIn('hostkeys', onboarding.STEPS)
        self.assertNotIn('hostkeys', onboarding.DEFAULT_STEPS)
        self.assertIn('VLYNTRO-HOSTKEYS-REPLACED', onboarding.BOOTSTRAP)
        self.assertLess(onboarding.BOOTSTRAP.index('remove_key\n'), onboarding.BOOTSTRAP.index('step hostkeys'))


if __name__ == '__main__':
    unittest.main()
