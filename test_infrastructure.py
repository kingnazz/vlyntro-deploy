"""Server ownership, maintenance, provider power operations and customer economics."""
import json
import unittest

import provider_mocks
import testkit
from control import ControlError
from test_lifecycle import add_host
from test_package import reference


class FleetProfileTests(unittest.TestCase):
    def setUp(self):
        self.h = testkit.harness(self)
        self.mocks = {key: factory() for key, factory in provider_mocks.MOCKS.items()}
        self.h.executor.provider_transport = lambda provider: self.mocks[provider]
        self.core = add_host(self.h, 'vlyntro-core-01')
        self.h.request('template-register', manifest=json.dumps(reference()))
        self.customer = self.h.request('customer-create', company='Northwind Glass')
        self.ssd = self.h.request('provider-connect', provider='ssdnodes', label='SSD Nodes', token=provider_mocks.TOKEN)['connection']

    def server(self, host='vlyntro-core-01'):
        return next(item for item in self.h.request('infrastructure')['servers'] if item['host'] == host)

    def test_profile_assigns_owner_class_cost_and_renewal(self):
        self.h.request('server-profile', host='vlyntro-core-01', owner='customer', customer=self.customer, **{'class': 'production'},
                       monthly_cost='19', currency='usd', renewal='2027-01-04')
        found = self.server()
        self.assertEqual(('customer', self.customer, 'production', '19.00', 'USD', '2027-01-04'),
                         (found['owner'], found['customer'], found['class'], found['monthly_cost'], found['currency'], found['renewal']))
        for bad in ({'owner': 'someone'}, {'class': 'gold'}, {'currency': 'dollars'}, {'renewal': '04/01/2027'},
                    {'monthly_cost': '-1'}, {'customer': 'nobody'}):
            with self.assertRaises(ControlError):
                self.h.request('server-profile', host='vlyntro-core-01', **bad)
        self.h.request('server-profile', host='vlyntro-core-01', owner='vlyntro')
        self.assertEqual(('vlyntro', ''), (self.server()['owner'], self.server()['customer']))

    def test_customer_owner_needs_a_customer(self):
        with self.assertRaisesRegex(ControlError, 'Choose the customer'):
            self.h.request('server-profile', host='vlyntro-core-01', owner='customer')

    def test_linking_an_ssd_nodes_server_takes_its_renewal_date(self):
        self.h.request('server-link', host='vlyntro-core-01', connection=self.ssd, remote_id='1234')
        found = self.server()
        self.assertEqual(('SSD Nodes', '2027-01-04', True), (found['provider'], found['renewal'], found['power']))
        with self.assertRaisesRegex(ControlError, 'Refresh the connection'):
            self.h.request('server-link', host='vlyntro-core-01', connection=self.ssd, remote_id='9999')
        add_host(self.h, 'arcsales-01')
        with self.assertRaisesRegex(ControlError, 'already linked'):
            self.h.request('server-link', host='arcsales-01', connection=self.ssd, remote_id='1234')

    def test_maintenance_stops_new_demos_and_deployments(self):
        self.h.request('server-maintenance', host='vlyntro-core-01', state='on', reason='Kernel update')
        with self.assertRaisesRegex(ControlError, 'No online server|maintenance'):
            self.h.request('demo-create', customer=self.customer, template='reference-crm')
        with self.assertRaisesRegex(ControlError, 'maintenance'):
            self.h.request('demo-create', customer=self.customer, template='reference-crm', server='vlyntro-core-01')
        with self.assertRaisesRegex(ControlError, 'reason'):
            self.h.request('server-maintenance', host='vlyntro-core-01', state='on')
        self.h.request('server-maintenance', host='vlyntro-core-01', state='off')
        self.assertEqual('provisioning', self.h.request('customer', customer=self.h.request(
            'demo-create', customer=self.customer, template='reference-crm')['customer'])['customer']['instances'][0]['status'])

    def test_reboot_needs_a_link_a_typed_phrase_and_maintenance_for_production(self):
        with self.assertRaisesRegex(ControlError, 'Link this server'):
            self.h.request('review', server='controller', project='vlyntro-core-01', action='reboot')
        self.h.request('server-link', host='vlyntro-core-01', connection=self.ssd, remote_id='1234')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO instances (id, customer, server, project, kind, template, version, status, created, updated) "
                       "VALUES ('i1', ?, 'vlyntro-core-01', 'crm-northwind', 'production', 'reference-crm', '1', 'active', 0, 0)",
                       (self.customer,))
        with self.assertRaisesRegex(ControlError, 'maintenance first'):
            self.h.request('review', server='controller', project='vlyntro-core-01', action='reboot')
        self.h.request('server-maintenance', host='vlyntro-core-01', state='on', reason='Provider maintenance')
        draft = self.h.request('review', server='controller', project='vlyntro-core-01', action='reboot')
        self.assertEqual('REBOOT vlyntro-core-01@controller', draft['phrase'])
        with self.assertRaises(ControlError):
            self.h.request('confirm', id=draft['id'], confirmation='REBOOT vlyntro-core-01')
        self.assertEqual([], [call for call in self.mocks['ssdnodes'].calls if call[0] == 'POST'])
        self.h.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        self.h.executor.run_job()
        self.assertEqual('succeeded', self.h.job(draft['id'])['status'])
        self.assertEqual(('POST', '/servers/1234/action/restart'), self.mocks['ssdnodes'].calls[-1][:2])

    def test_viewers_see_no_money_and_cannot_change_profiles(self):
        self.h.request('customer-account', customer=self.customer, monthly_revenue='300', currency='USD')
        view = self.h.request('infrastructure', auth=testkit.VIEW)
        self.assertEqual(([], []), (view['economics']['customers'], view['renewals']))
        for route, fields in (('server-profile', {'host': 'vlyntro-core-01', 'owner': 'vlyntro'}),
                              ('server-maintenance', {'host': 'vlyntro-core-01', 'state': 'on', 'reason': 'x'}),
                              ('customer-account', {'customer': self.customer, 'monthly_revenue': '1'})):
            with self.assertRaisesRegex(ControlError, 'Operator role'):
                self.h.request(route, auth=testkit.VIEW, **fields)


class EconomicsTests(unittest.TestCase):
    def setUp(self):
        self.h = testkit.harness(self)
        for host in ('vlyntro-core-01', 'arcsales-01'):
            self.h.request('register', host=host, label=host, environment='production')
        self.a = self.h.request('customer-create', company='Acme')
        self.b = self.h.request('customer-create', company='Bravo')
        with self.h.executor.store.connection(write=True) as db:
            for instance, customer, server in (('1', self.a, 'vlyntro-core-01'), ('2', self.b, 'vlyntro-core-01'), ('3', self.a, 'arcsales-01')):
                db.execute("INSERT INTO instances (id, customer, server, project, kind, template, version, status, created, updated) "
                           "VALUES (?, ?, ?, ?, 'demo', 't', '1', 'active', 0, 0)", (instance, customer, server, 'demo-' + instance))

    def money(self):
        data = self.h.request('infrastructure')['economics']
        return {item['company']: item for item in data['customers']}, data

    def test_dedicated_cost_is_the_customers_and_shared_cost_is_split(self):
        self.h.request('server-profile', host='vlyntro-core-01', monthly_cost='20', currency='USD')
        self.h.request('server-profile', host='arcsales-01', owner='customer', customer=self.a, monthly_cost='12', currency='USD')
        self.h.request('customer-account', customer=self.a, monthly_revenue='100', currency='USD', renewal='2027-02-01')
        self.h.request('customer-account', customer=self.b, monthly_revenue='40', currency='USD')
        people, data = self.money()
        self.assertEqual(({'USD': '22.00'}, '78.00'), (people['Acme']['costs'], people['Acme']['margin']))
        self.assertEqual(({'USD': '10.00'}, '30.00'), (people['Bravo']['costs'], people['Bravo']['margin']))
        self.assertEqual({'USD': {'revenue': '140.00', 'cost': '32.00', 'margin': '108.00'}}, data['totals'])

    def test_unused_shared_server_is_overhead_and_mixed_currencies_have_no_margin(self):
        self.h.request('register', host='spare-01', label='Spare', environment='development')
        self.h.request('server-profile', host='spare-01', monthly_cost='5', currency='EUR')
        self.h.request('server-profile', host='arcsales-01', owner='customer', customer=self.a, monthly_cost='12', currency='EUR')
        self.h.request('customer-account', customer=self.a, monthly_revenue='100', currency='USD')
        people, data = self.money()
        self.assertEqual({'EUR': '5.00'}, data['overhead'])
        self.assertIsNone(people['Acme']['margin'])
        self.assertTrue(people['Acme']['mixed'])

    def test_renewals_within_sixty_days_are_listed_in_date_order(self):
        import time
        soon = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 10 * 86400))
        sooner = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 3 * 86400))
        self.h.request('server-profile', host='arcsales-01', renewal=soon, monthly_cost='12', currency='USD')
        self.h.request('customer-account', customer=self.b, renewal=sooner, monthly_revenue='40', currency='USD')
        self.h.request('server-profile', host='vlyntro-core-01', renewal='2099-01-01')
        due = self.h.request('infrastructure')['renewals']
        self.assertEqual([('customer', 'Bravo'), ('server', 'arcsales-01')], [(item['kind'], item['subject']) for item in due])


if __name__ == '__main__':
    unittest.main()
