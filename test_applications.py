"""Stages 6 and 7: packages from GitHub, DNS zones, the deployment wizard and its pipeline, and application management.

Agent actions are patched on a real in-process agent, so every job goes through dispatch, signed delivery and
completion exactly as in production. GitHub and Cloudflare are mocks shaped like their documented responses.
"""
import base64
import json
import re
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import applications
import backups
import pages_apps
import testkit
from control import ControlError
from test_lifecycle import add_host
from test_package import reference

ROOT = Path(__file__).resolve().parent
SHA = 'c' * 40
ZONE_ID = 'f' * 32


def site(version='1.0.0', repository='kingnazz/reference-site'):
    text = (ROOT / 'ops/reference-site/vlyntro-package.template.json').read_text()
    text = text.replace('SITE_VERSION', version).replace('SOURCE_REVISION', SHA).replace(
        'IMAGE_DIGEST', 'localhost:5000/reference-site@sha256:' + version.replace('.', '').ljust(64, 'a'))
    data = json.loads(text)
    data['source']['repository'] = repository
    return data


class Services:
    """GitHub and Cloudflare, in one transport. ``calls`` records every request."""

    def __init__(self):
        self.calls, self.files, self.records = [], {}, []

    def __call__(self, method, url, token, body=None):
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append((method, parts.netloc, parts.path, query, body, token))
        if parts.netloc == 'api.github.com':
            match = re.fullmatch(r'/repos/([^/]+)/([^/]+)/(commits|contents)/(.+)', parts.path)
            if not match:
                return 404, {}
            owner, repo, kind, rest = match.groups()
            if (owner, repo) not in self.files:
                return 404, {'message': 'Not Found'}
            if kind == 'commits':
                return 200, {'sha': SHA}
            if query.get('ref') != SHA or rest != 'vlyntro-package.json':
                return 404, {}
            raw = json.dumps(self.files[(owner, repo)]).encode()
            return 200, {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(raw).decode(), 'sha': 'd' * 40}
        if parts.netloc == 'api.cloudflare.com':
            if token != 'cf-token-' + 'x' * 30:
                return 403, {'success': False}
            if parts.path == '/client/v4/zones':
                return 200, {'success': True, 'result': [{'id': ZONE_ID, 'name': 'apps.example', 'status': 'active'}]
                             if query.get('name') == 'apps.example' else []}
            if parts.path == f'/client/v4/zones/{ZONE_ID}/dns_records' and method == 'GET':
                return 200, {'success': True, 'result': [item for item in self.records
                                                         if item['name'] == query.get('name.exact') and item['type'] == query.get('type')]}
            if parts.path == f'/client/v4/zones/{ZONE_ID}/dns_records' and method == 'POST':
                self.records.append(body)
                return 200, {'success': True, 'result': {**body, 'id': 'r' * 32}}
        return 404, {}


class Base(unittest.TestCase):
    def setUp(self):
        self.h = testkit.harness(self)
        self.services = Services()
        self.h.executor.service_transport = lambda service: self.services
        self.host = add_host(self.h, 'vlyntro-core-01')
        self.h.request('server-update', host='vlyntro-core-01', address='192.0.2.41')
        path = self.h.root / 'vlyntro-core-01-policy.json'
        policy = json.loads(path.read_text())
        policy['packages']['prefixes'] = ['demo-', 'crm-', 'dev-', 'site-', 'app-']
        path.write_text(json.dumps(policy))
        self.host.telemetry()
        self.h.request('template-register', manifest=json.dumps(reference()))
        self.customer = self.h.request('customer-create', company='Northwind Glass')
        self.results = {}
        self.calls = []
        # These tests cover the controller. The agent's own check needs a project it rendered on disk, which only the
        # acceptance (ops/verify-applications.py) creates, so it is bypassed here and exercised there.
        local = patch('agent.permitted', lambda policy, project, action: {})
        local.start()
        self.addCleanup(local.stop)
        for action in ('provision', 'dns-check', 'health-check', 'configure', 'upgrade', 'suspend', 'resume', 'go-live'):
            self.host.actions[action] = self.fake(action)

    def fake(self, action):
        def run(agent, command, rule):
            self.calls.append((action, command))
            result = self.results.get(action, {'detail': f'{action} done'})
            if isinstance(result, Exception):
                raise result
            return dict(result)
        return run

    def report(self, project, actions=('dns-check', 'health-check', 'configure', 'upgrade', 'suspend', 'resume', 'go-live', 'logs')):
        """The agent's next report lists the project it now runs, with the actions its local policy allows."""
        with self.h.executor.store.connection(write=True) as db:
            reported = json.loads(db.execute("SELECT policy FROM telemetry WHERE server='vlyntro-core-01'").fetchone()[0])
            reported[project] = {'environment': 'production', 'actions': list(actions), 'services': ['web'], 'logs': True,
                                 'budget': '', 'singletons': []}
            db.execute("UPDATE telemetry SET policy=? WHERE server='vlyntro-core-01'", (json.dumps(reported),))

    def drain(self):
        """Run queued jobs and let the agent execute them, until nothing is left."""
        for _ in range(20):
            busy = self.h.executor.run_job()
            self.host.poll()
            if not busy:
                return

    def deployment(self, instance):
        return next(item for item in self.h.request('app', instance=instance)['deployments'] if item['kind'] == 'deploy')

    def step(self, instance, key):
        return next(item for item in self.deployment(instance)['steps'] if item['key'] == key)

    def advance(self, rounds=12):
        for _ in range(rounds):
            applications.pump(self.h.executor)
            self.drain()
            with self.h.executor.store.connection(write=True) as db:  # Let the pipeline's pacing pass at once.
                for item in db.execute('SELECT id, steps FROM deployments').fetchall():
                    steps = json.loads(item['steps'])
                    for step in steps:
                        step['at'] = step.get('at', 0) - 120
                    db.execute('UPDATE deployments SET steps=? WHERE id=?', (json.dumps(steps), item['id']))

    def deploy(self, **fields):
        values = {'template': 'reference-crm', 'slug': 'northwind', 'customer': self.customer, 'environment': 'production',
                  'server': 'vlyntro-core-01', 'domain': 'crm.northwind.example', 'login_email': 'dana@northwind.example', **fields}
        return self.h.request('app-deploy', **values)


class PackageSourceTests(Base):
    def test_github_package_is_read_at_a_commit_and_registered(self):
        self.services.files[('kingnazz', 'reference-site')] = site()
        made = self.h.request('source-connect', owner='kingnazz', repo='reference-site')
        self.assertEqual(('reference-site', '1.0.0'), (made['name'], made['version']))
        contents = next(call for call in self.services.calls if '/contents/' in call[2])
        self.assertEqual(SHA, contents[3]['ref'], 'the manifest is read at the resolved commit, not a moving branch')
        templates = {item['name']: item for item in self.h.request('apps')['templates']}
        self.assertEqual('website', templates['reference-site']['category'])
        source = self.h.request('apps')['sources'][0]
        self.assertEqual((SHA, '1.0.0'), (source['revision'], source['version']))
        self.services.files[('kingnazz', 'reference-site')] = site('1.1.0')
        self.assertEqual({'source': made['source'], 'version': '1.1.0', 'new': True},
                         self.h.request('source-refresh', source=made['source']))
        self.assertEqual(['1.1.0', '1.0.0'], [item['version'] for item in applications.versions(self.h.executor, 'reference-site')])

    def test_a_manifest_from_another_repository_is_refused(self):
        self.services.files[('someone', 'fork')] = site(repository='kingnazz/reference-site')
        with self.assertRaisesRegex(ControlError, 'different source repository'):
            self.h.request('source-connect', owner='someone', repo='fork')
        self.assertNotIn('reference-site', [item['name'] for item in self.h.request('apps')['templates']])

    def test_private_repository_token_is_sealed_and_never_returned(self):
        token = 'github_pat_' + 'A' * 40
        self.services.files[('kingnazz', 'reference-site')] = site()
        self.h.request('source-connect', owner='kingnazz', repo='reference-site', token=token)
        self.assertEqual(token, self.services.calls[-1][5])
        self.assertNotIn(token, json.dumps(self.h.request('apps')))
        with self.h.executor.store.connection() as db:
            self.assertNotIn(token, json.dumps([dict(row) for row in db.execute('SELECT * FROM package_sources')]))
            self.assertNotIn(token, json.dumps([dict(row) for row in db.execute('SELECT * FROM journal')]))

    def test_inputs_cannot_steer_the_request_elsewhere(self):
        for fields in ({'owner': '../x', 'repo': 'r'}, {'owner': 'o', 'repo': '..'}, {'owner': 'o', 'repo': 'r', 'path': '../../x.json'},
                       {'owner': 'o', 'repo': 'r', 'ref': 'main?x=1'}):
            with self.subTest(fields), self.assertRaises(ControlError):
                self.h.request('source-connect', **fields)
        self.assertEqual([], self.services.calls)


class ZoneTests(Base):
    TOKEN = 'cf-token-' + 'x' * 30

    def test_records_are_created_but_never_changed(self):
        self.h.request('zone-connect', zone='apps.example', token=self.TOKEN)
        zone = applications.zone_for(self.h.executor, 'crm.northwind.apps.example')
        self.assertEqual('record created', applications.ensure_record(self.h.executor, zone, 'crm.northwind.apps.example', '192.0.2.41'))
        self.assertEqual('already points to the server',
                         applications.ensure_record(self.h.executor, zone, 'crm.northwind.apps.example', '192.0.2.41'))
        with self.assertRaisesRegex(ControlError, 'never changes an existing record'):
            applications.ensure_record(self.h.executor, zone, 'crm.northwind.apps.example', '203.0.113.9')
        self.assertEqual({'GET', 'POST'}, {call[0] for call in self.services.calls if call[1] == 'api.cloudflare.com'})
        created = self.services.records[0]
        self.assertEqual(('A', False, 1), (created['type'], created['proxied'], created['ttl']))
        self.assertNotIn(self.TOKEN, json.dumps(self.h.request('apps')))

    def test_a_token_that_cannot_see_the_zone_is_refused(self):
        with self.assertRaisesRegex(ControlError, 'cannot see'):
            self.h.request('zone-connect', zone='other.example', token=self.TOKEN)
        self.assertEqual([], self.h.request('apps')['zones'])


class WizardTests(Base):
    def test_production_crm_provisions_staged_with_size_domain_and_login(self):
        made = self.deploy(size='large')
        self.drain()
        action, command = self.calls[0]
        instance = command['args']['instance']
        self.assertEqual(('provision', 'crm-northwind'), (action, command['project']))
        self.assertEqual(('production', 'staged', 'large'), (instance['profile'], instance['activation'], instance['size']))
        self.assertEqual({'app': 'crm.northwind.example'}, instance['hostnames'])
        self.assertFalse(command['args']['gate'])
        login = self.h.request('reveal', instance=made['instance'])
        self.assertEqual('dana@northwind.example', login['email'])
        self.assertNotIn(login['password'], json.dumps(command))

    def test_website_and_development_names_follow_the_category_and_environment(self):
        self.h.request('template-register', manifest=json.dumps(site()))
        self.assertEqual('site-harbor', self.deploy(template='reference-site', slug='harbor', domain='harbor.example')['project'])
        self.assertEqual('dev-harbor', self.deploy(template='reference-site', slug='harbor', environment='development',
                                                   domain='dev.harbor.example')['project'])
        self.assertEqual('demo-harbor', self.deploy(slug='harbor', environment='demo', domain='')['project'])

    def test_refusals(self):
        with self.assertRaisesRegex(ControlError, 'always backed up'):
            self.deploy(backups='off')
        self.deploy()
        with self.assertRaisesRegex(ControlError, 'already'):
            self.deploy(slug='northwind-two')  # Same domain
        with self.assertRaisesRegex(ControlError, 'already exists'):
            self.deploy(domain='other.example')  # Same project
        with self.assertRaisesRegex(ControlError, 'Operator role'):
            self.h.request('app-deploy', auth=testkit.VIEW, template='reference-crm', slug='x', server='vlyntro-core-01')

    def test_maintenance_and_offline_servers_are_refused(self):
        self.h.request('server-maintenance', host='vlyntro-core-01', state='on', reason='Kernel update')
        with self.assertRaisesRegex(ControlError, 'maintenance'):
            self.deploy()

    def test_pipeline_creates_dns_checks_https_and_health_then_finishes(self):
        self.h.request('zone-connect', zone='apps.example', token=ZoneTests.TOKEN)
        made = self.deploy(domain='crm.northwind.apps.example')
        self.results['provision'] = {'activation': 'staged', 'detail': 'crm-northwind is running'}
        self.results['dns-check'] = {'ready': True, 'detail': 'crm.northwind.apps.example: ready'}
        self.results['health-check'] = {'healthy': True, 'detail': 'crm.northwind.apps.example: healthy'}
        self.drain()
        self.report('crm-northwind')
        self.advance()
        self.assertEqual('done', self.step(made['instance'], 'provision')['status'])
        address = next(item for item in self.h.request('fleet')['servers'] if item['host'] == 'vlyntro-core-01')['address']
        self.assertEqual([('crm.northwind.apps.example', address)], [(item['name'], item['content']) for item in self.services.records])
        checks = [command for action, command in self.calls if action == 'dns-check']
        self.assertEqual({'hostnames': ['crm.northwind.apps.example'], 'expected': [address]}, checks[0]['args'])
        self.assertEqual('done', self.step(made['instance'], 'dns')['status'])
        self.assertEqual('done', self.step(made['instance'], 'https')['status'])
        self.assertEqual('skipped', self.step(made['instance'], 'backups')['status'], 'no backup server configured in this test')
        self.assertEqual('succeeded', self.deployment(made['instance'])['status'])
        self.assertEqual('staged', self.h.request('app', instance=made['instance'])['app']['status'])

    def test_dns_without_a_zone_shows_the_record_and_waits(self):
        made = self.deploy()
        self.results['dns-check'] = {'ready': False, 'detail': 'crm.northwind.example: not yet'}
        self.drain()
        self.report('crm-northwind')
        self.advance(4)
        dns = self.step(made['instance'], 'dns')
        self.assertEqual('running', dns['status'])
        self.assertIn('Create this record: crm.northwind.example A', dns['detail'])
        self.assertEqual('pending', self.step(made['instance'], 'https')['status'])
        self.assertEqual([], self.services.records)

    def test_unhealthy_application_fails_the_deployment_after_repeated_checks(self):
        made = self.deploy()
        self.results['dns-check'] = {'ready': True}
        self.results['health-check'] = {'healthy': False, 'detail': 'crm.northwind.example: invalid'}
        self.drain()
        self.report('crm-northwind')
        with patch.object(applications, 'HEALTH_ATTEMPTS', 3):
            self.advance(10)
        self.assertEqual('failed', self.step(made['instance'], 'https')['status'])
        self.assertEqual('failed', self.deployment(made['instance'])['status'])

    def test_failed_provision_fails_the_deployment(self):
        made = self.deploy()
        self.results['provision'] = ControlError('A service stopped while starting')
        self.drain()
        self.advance(2)
        self.assertEqual('failed', self.step(made['instance'], 'provision')['status'])

    def test_a_server_being_bought_receives_the_deployment_when_it_comes_online(self):
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO provisions (id, connection, provider, host, name, label, region, plan, image, price, currency, "
                       "environment, status, actor, created, updated) VALUES ('p1', 'c', 'hetzner', 'vlyntro-core-01', 'n', 'l', 'r', 'p', "
                       "'i', '4.51', 'EUR', 'production', 'creating', 'x', 0, 0)")
        with patch('lifecycle.capable', side_effect=ControlError('The server must be online')):
            made = self.deploy(server='purchase:p1')
            self.assertTrue(made['waiting'])
            applications.pump(self.h.executor)
        self.assertEqual('waiting for server', self.h.request('app', instance=made['instance'])['app']['status'])
        applications.pump(self.h.executor)
        self.drain()
        self.assertEqual('provision', self.calls[0][0])


class ManagementTests(Base):
    def setUp(self):
        super().setUp()
        self.made = self.deploy()
        self.results['provision'] = {'activation': 'staged'}
        self.drain()
        self.report('crm-northwind')
        self.id = self.made['instance']

    def history(self):
        return [(item['kind'], item['status']) for item in self.h.request('app', instance=self.id)['deployments'] if item['kind'] != 'deploy']

    def test_secrets_are_sealed_write_only_and_limited_to_declared_names(self):
        with self.assertRaisesRegex(ControlError, 'not a variable this package declares'):
            self.h.request('app-secrets', instance=self.id, **{'secret.PATH': '/tmp'})
        self.results['configure'] = {'variables': ['OUTBOUND_TEST_URL'], 'detail': 'set'}
        self.h.request('app-secrets', instance=self.id, **{'secret.OUTBOUND_TEST_URL': 'https://hooks.example/secret-value'})
        self.drain()
        command = next(command for action, command in self.calls if action == 'configure')
        self.assertNotIn('secret-value', json.dumps(command), 'values travel sealed to the server')
        view = self.h.request('app', instance=self.id)
        self.assertNotIn('secret-value', json.dumps(view))
        self.assertEqual([{'name': 'OUTBOUND_TEST_URL', 'label': 'Outbound test URL', 'required': False, 'set': True}], view['secrets'])
        self.assertEqual([('configure', 'succeeded')], self.history())

    def test_go_live_needs_the_phrase(self):
        with self.assertRaisesRegex(ControlError, 'GO LIVE crm-northwind'):
            self.h.request('app-go-live', instance=self.id, confirmation='go live')
        self.h.request('app-go-live', instance=self.id, confirmation='GO LIVE crm-northwind')
        self.drain()
        self.assertEqual('active', self.h.request('app', instance=self.id)['app']['status'])

    def test_update_and_rollback_by_version(self):
        self.h.request('template-register', manifest=json.dumps({**reference(), 'version': '1.1.0'}))
        self.results['upgrade'] = {'package': 'reference-crm@1.1.0', 'detail': 'Updated'}
        self.h.request('app-update', instance=self.id, version='1.1.0')
        self.drain()
        update = next(command for action, command in self.calls if action == 'upgrade')
        self.assertEqual(('1.1.0', False), (update['args']['manifest']['version'], update['args']['rollback']))
        self.assertEqual('1.1.0', self.h.request('app', instance=self.id)['app']['version'])
        self.results['upgrade'] = {'package': 'reference-crm@1.0.0', 'detail': 'Rolled back'}
        self.h.request('app-rollback', instance=self.id, confirmation='ROLL BACK crm-northwind')
        self.drain()
        rollback = [command for action, command in self.calls if action == 'upgrade'][-1]
        self.assertEqual(('1.0.0', True), (rollback['args']['manifest']['version'], rollback['args']['rollback']))
        self.assertEqual('1.0.0', self.h.request('app', instance=self.id)['app']['version'])
        self.assertEqual([('rollback', 'succeeded'), ('update', 'succeeded')], self.history())

    def test_upgrade_takes_a_recovery_point_first(self):
        self.assertIn('upgrade', backups.PROTECTED)
        import backup_agent
        self.assertEqual('pre-deploy', backup_agent.PRE_ACTION_KINDS['upgrade'])

    def test_archive_needs_the_phrase_and_a_recent_point_for_production(self):
        with self.assertRaisesRegex(ControlError, 'Take a backup first'):
            self.h.request('app-archive', instance=self.id, confirmation='ARCHIVE crm-northwind')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backups (id, server, project, created, status) VALUES ('b1', 'vlyntro-core-01', 'crm-northwind', ?, "
                       "'succeeded')", (int(time.time()),))
        with self.assertRaisesRegex(ControlError, 'Type ARCHIVE'):
            self.h.request('app-archive', instance=self.id, confirmation='yes')
        self.h.request('app-archive', instance=self.id, confirmation='ARCHIVE crm-northwind')
        self.drain()
        self.assertEqual('archived', self.h.request('app', instance=self.id)['app']['status'])
        self.h.request('app-unarchive', instance=self.id)
        self.drain()
        self.assertEqual('staged', self.h.request('app', instance=self.id)['app']['status'])

    def test_delete_is_typed_needs_production_archived_and_keeps_backups(self):
        with self.assertRaisesRegex(ControlError, 'Take a backup first: production is deleted only'):
            self.h.request('app-delete', instance=self.id, confirmation='DELETE crm-northwind')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backups (id, server, project, created, status) VALUES ('b1', 'vlyntro-core-01', 'crm-northwind', ?, "
                       "'succeeded')", (int(time.time()),))
        self.h.request('app-archive', instance=self.id, confirmation='ARCHIVE crm-northwind')
        self.drain()
        # The server's own policy decides: without teardown in its package actions, deleting is refused.
        self.assertFalse(self.h.request('app', instance=self.id)['deletable'])
        with self.assertRaisesRegex(ControlError, 'does not allow deleting'):
            self.h.request('app-delete', instance=self.id, confirmation='DELETE crm-northwind')
        self.report('crm-northwind', ('dns-check', 'health-check', 'configure', 'upgrade', 'suspend', 'resume', 'go-live', 'logs', 'teardown'))
        self.host.actions['teardown'] = self.fake('teardown')
        self.assertTrue(self.h.request('app', instance=self.id)['deletable'])
        page = pages_apps.app_page(self.h.request('app', instance=self.id), 'csrf', True)
        self.assertIn('action="/control/app-delete"', page)
        self.assertIn('DELETE crm-northwind', page)
        self.assertFalse(self.h.request('app', auth=testkit.VIEW, instance=self.id)['deletable'])
        with self.assertRaisesRegex(ControlError, 'Operator role'):
            self.h.request('app-delete', auth=testkit.VIEW, instance=self.id, confirmation='DELETE crm-northwind')
        with self.assertRaisesRegex(ControlError, 'Type DELETE crm-northwind'):
            self.h.request('app-delete', instance=self.id, confirmation='DELETE')
        self.h.request('app-delete', instance=self.id, confirmation='DELETE crm-northwind')
        self.drain()
        teardown = [command for action, command in self.calls if action == 'teardown'][-1]
        self.assertEqual('DELETE crm-northwind', teardown['args']['confirm'])  # The agent's own confirmation.
        self.assertEqual('deleted', self.h.request('app', instance=self.id)['app']['status'])
        self.assertEqual(('delete', 'succeeded'), self.history()[0])
        self.assertNotIn(self.id, [app['id'] for app in self.h.request('apps')['apps']])
        with self.h.executor.store.connection() as db:
            self.assertEqual(1, db.execute("SELECT count(*) FROM backups WHERE project='crm-northwind'").fetchone()[0])
        with self.assertRaisesRegex(ControlError, 'already deleted'):
            self.h.request('app-delete', instance=self.id, confirmation='DELETE crm-northwind')

    def test_clone_restores_on_the_same_server_and_keeps_the_sources_backups(self):
        with self.assertRaisesRegex(ControlError, 'Back this application up first'):
            self.h.request('app-clone', instance=self.id, slug='northwind-test')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('vlyntro-core-01', 'crm-northwind', 'r-1', ?, ?, 'active', 0)",
                       (backups.seal(self.h.executor, 'x' * 43, 'rest:r-1'), backups.seal(self.h.executor, 'y' * 43, 'repo:r-1')))
            db.execute("INSERT INTO backups (id, server, project, created, status, snapshot) VALUES ('b1', 'vlyntro-core-01', "
                       "'crm-northwind', ?, 'succeeded', ?)", (int(time.time()), 'e' * 64))
        with patch.object(backups, 'settings', return_value={**backups.DEFAULTS, 'servers_url': 'https://nas.example:8000'}):
            made = self.h.request('app-clone', instance=self.id, slug='northwind-test')
            self.drain()
        command = [command for action, command in self.calls if action == 'provision'][-1]
        self.assertEqual(('dev-northwind-test', 'demo', True), (command['project'], command['args']['instance']['profile'], command['args']['clone']))
        self.assertEqual('e' * 64, command['args']['restore_snapshot'])
        with self.h.executor.store.connection() as db:
            self.assertEqual([], db.execute("SELECT * FROM jobs WHERE action='backup-adopt'").fetchall(),
                             'the source keeps its repository')
            self.assertEqual('vlyntro-core-01', db.execute("SELECT server FROM backup_repositories WHERE user='r-1'").fetchone()[0])
        clone = self.h.request('app', instance=made['instance'])['app']
        self.assertEqual(('development', 'vlyntro-core-01'), (clone['kind'], clone['server']))

    def test_viewers_cannot_manage(self):
        for route, fields in (('app-secrets', {'secret.OUTBOUND_TEST_URL': 'x'}), ('app-update', {'version': '1'}),
                              ('app-archive', {'confirmation': 'ARCHIVE crm-northwind'}), ('app-clone', {})):
            with self.subTest(route), self.assertRaisesRegex(ControlError, 'Operator role'):
                self.h.request(route, auth=testkit.VIEW, instance=self.id, **fields)


if __name__ == '__main__':
    unittest.main()
