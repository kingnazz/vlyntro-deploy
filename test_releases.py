"""Phase 7: production releases of reviewed repository applications.

Every job goes through the real controller, signed delivery and a real in-process agent on two servers: a staging
server (repository staging) and a production server (repository releases). Agent actions are patched as in
test_applications, so these tests cover the controller's lifecycle; the agent's own checks are covered at the end.
"""
import json
import os
import unittest
from unittest.mock import patch

import applications
import instances
import package
import releases
import testkit
from control import ControlError
from test_lifecycle import add_host, packaged_policy
import test_repositories
from test_repositories import REF_IMAGE, REVISION, RUN

PROD = 'northwind-vps'
NEWER = 'd' * 40
NEWER_IMAGE = REF_IMAGE.replace('b' * 64, 'e' * 64)
HOST = 'shop.northwind.example'
ACTIONS = ('provision', 'dns-check', 'health-check', 'configure', 'upgrade', 'suspend', 'resume', 'go-live')


class ReleaseTests(test_repositories.RepositoryTests):
    def setUp(self):
        super().setUp()
        self.prod = add_host(self.h, PROD)
        self.h.request('server-update', host=PROD, address='192.0.2.88')
        path = self.h.root / f'{PROD}-policy.json'
        policy = json.loads(path.read_text())
        policy['packages'] = {**packaged_policy(self.h, PROD), 'prefixes': ['app-'], 'registries': ['ghcr.io/kingnazz/'],
                              'repository_release': True}
        path.write_text(json.dumps(policy))
        self.prod.telemetry()
        for action in ACTIONS:
            self.prod.actions[action] = self.fake(action)
        ready = patch('releases.backups_ready', return_value=True)
        ready.start()
        self.addCleanup(ready.stop)

    # Helpers ------------------------------------------------------------------------------------------------------

    def drain(self):
        for _ in range(30):
            busy = self.h.executor.run_job()
            self.host.poll()
            self.prod.poll()
            if not busy:
                return

    def report_prod(self, project):
        with self.h.executor.store.connection(write=True) as db:
            reported = json.loads(db.execute('SELECT policy FROM telemetry WHERE server=?', (PROD,)).fetchone()[0])
            reported[project] = {'environment': 'production', 'actions': ['dns-check', 'health-check', 'configure', 'upgrade',
                                                                          'go-live', 'logs'],
                                 'services': ['web'], 'logs': True, 'budget': '', 'singletons': []}
            db.execute('UPDATE telemetry SET policy=? WHERE server=?', (json.dumps(reported), PROD))

    def pump(self, rounds=8):
        for _ in range(rounds):
            applications.pump(self.h.executor)
            releases.pump(self.h.executor)
            self.drain()
            with self.h.executor.store.connection(write=True) as db:  # Let pacing pass at once.
                for table in ('deployments', 'production_releases'):
                    for item in db.execute(f'SELECT id, steps FROM {table}').fetchall():
                        steps = json.loads(item['steps'])
                        for entry in steps:
                            entry['at'] = entry.get('at', 0) - 120
                        db.execute(f'UPDATE {table} SET steps=? WHERE id=?', (json.dumps(steps), item['id']))

    def staged_provision(self):
        """What the agent reports for a production instance provisioned staged (activation follows health)."""
        self.results['provision'] = {'activation': 'staged', 'detail': 'provision done'}

    def plan(self, release_id):
        return self.h.request('release', release=release_id)['release']

    def healthy(self, host=HOST, status=200, certificate='public'):
        self.results['health-check'] = {'healthy': status < 400 and certificate == 'public',
                                        'hosts': {host: {'certificate': certificate, 'status': status}}}

    def promote(self, source, **fields):
        self.staged_provision()
        view = self.h.request('release_plan', instance=source, server=PROD, slug='shop', domain=HOST, **fields)
        return view, self.h.request('release-promote', instance=source, server=PROD, slug='shop', domain=HOST,
                                    confirmation=view['phrase'], **fields)

    def live(self):
        """Stage the reviewed release, promote it, and finish every step."""
        staged = self.staged()
        view, made = self.promote(staged['instance'])
        self.pump(3)
        self.report_prod(view['project'])
        self.results['dns-check'] = {'ready': True, 'dns': {HOST: {'ready': True, 'addresses': ['192.0.2.88']}}}
        self.healthy()
        self.pump()
        return staged, made

    def stage_newer(self, staged):
        self.git.publish(NEWER, RUN + 1, NEWER_IMAGE)
        review = self.review(instance=staged['instance'])
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{NEWER}', 'detail': 'Updated'}
        self.h.request('repository-update', review=review['review'], instance=staged['instance'],
                       confirmation=f'UPDATE {staged["project"]}')
        self.drain()

    def jobs(self, action, server=PROD):
        with self.h.executor.store.connection() as db:
            return [dict(row) for row in db.execute('SELECT * FROM jobs WHERE action=? AND server=? ORDER BY created, rowid',
                                                    (action, server))]

    # First release ------------------------------------------------------------------------------------------------

    def test_first_promotion_is_explicit_preflighted_staged_then_activated(self):
        staged = self.staged()
        view = self.h.request('release_plan', instance=staged['instance'], server=PROD, slug='shop', domain=HOST)
        self.assertTrue(view['ready'], view['checks'])
        self.assertEqual({'staging', 'approval', 'release', 'stateless', 'server', 'policy', 'capacity', 'backups', 'domains',
                          'exclusive', 'variables'}, {item['key'] for item in view['checks']})
        self.assertEqual(f'PROMOTE app-shop {REVISION[:12]}', view['phrase'])
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('release-promote', auth=testkit.VIEW, instance=staged['instance'], server=PROD, slug='shop',
                           domain=HOST, confirmation=view['phrase'])
        with self.assertRaisesRegex(ControlError, 'Type PROMOTE'):
            self.h.request('release-promote', instance=staged['instance'], server=PROD, slug='shop', domain=HOST)
        self.staged_provision()
        made = self.h.request('release-promote', instance=staged['instance'], server=PROD, slug='shop', domain=HOST,
                              confirmation=view['phrase'])
        with self.assertRaisesRegex(ControlError, 'Preflight|in progress'):
            self.h.request('release-promote', instance=staged['instance'], server=PROD, slug='shop', domain=HOST,
                           confirmation=view['phrase'])
        self.calls.clear()
        self.pump(3)
        provision = next(command for action, command in self.calls if action == 'provision')
        instance = provision['args']['instance']
        self.assertEqual(('production', True, 'staged', 'app-shop'), (instance['profile'], instance['repository_release'],
                                                                    instance['activation'], provision['project']))
        self.assertNotIn('repository_stage', instance)
        self.assertFalse(provision['args']['gate'])
        self.assertEqual(REF_IMAGE, provision['args']['manifest']['images']['web'])
        self.assertEqual('running', self.plan(made['release'])['state'])
        self.assertEqual([], [action for action, _ in self.calls if action == 'go-live'], 'not active before health')
        self.report_prod('app-shop')
        self.results['dns-check'] = {'ready': True, 'dns': {HOST: {'ready': True, 'addresses': ['192.0.2.88']}}}
        self.healthy()
        self.pump()
        plan = self.plan(made['release'])
        self.assertEqual('active', plan['state'], plan)
        self.assertEqual(['done'] * 3, [item['status'] for item in plan['steps']])
        self.assertIn('go-live', [action for action, _ in self.calls])
        app = self.h.request('app', instance=made['application'])['app']
        self.assertEqual(('active', REVISION, 'production'), (app['status'], app['version'], app['kind']))
        with self.h.executor.store.connection() as db:
            events = [row['detail'] for row in db.execute("SELECT detail FROM journal WHERE action='release'")]
        self.assertTrue(events)

    def test_runtime_values_are_required_sealed_to_production_and_never_stored_plain(self):
        self.git.release['manifest']['env'] = {'API_KEY': {'supply': True, 'label': 'API key', 'required': True, 'secret': True,
                                                           'profiles': ['demo', 'production']}}
        self.git.archive = None
        staged = self.staged()
        view = self.h.request('release_plan', instance=staged['instance'], server=PROD, slug='shop', domain=HOST)
        self.assertFalse(view['ready'])
        self.assertIn('Enter: API key', [item['detail'] for item in view['checks'] if not item['ok']])
        with self.assertRaisesRegex(ControlError, 'Preflight did not pass'):
            self.promote(staged['instance'])
        with self.assertRaisesRegex(ControlError, 'not a runtime variable'):
            self.promote(staged['instance'], **{'env.OTHER': 'x'})
        secret = 'sk-test-' + 'q' * 30
        _, made = self.promote(staged['instance'], **{'env.API_KEY': secret})
        self.calls.clear()
        self.pump(3)
        provision = next(command for action, command in self.calls if action == 'provision')
        self.assertTrue(provision['args']['supplied'])
        self.assertNotIn(secret, json.dumps(provision))
        with self.h.executor.store.connection() as db:
            self.assertNotIn(secret, str(list(db.iterdump())))
        self.assertEqual(['API_KEY'], self.h.request('app', instance=made['application'])['secrets'] and
                         [item['name'] for item in self.h.request('app', instance=made['application'])['secrets'] if item['set']])

    def test_preflight_refuses_unverified_revoked_unsafe_or_conflicting_promotions(self):
        staged = self.staged()
        source = staged['instance']
        cases = []
        with patch('releases.backups_ready', return_value=False):
            cases.append(('backups', self.h.request('release_plan', instance=source, server=PROD, slug='shop', domain=HOST)))
        with patch.dict(os.environ, {'VLYNTRO_REPOSITORY_POLICY': json.dumps({})}):
            cases.append(('approval', self.h.request('release_plan', instance=source, server=PROD, slug='shop', domain=HOST)))
        cases.append(('server', self.h.request('release_plan', instance=source, server='vlyntro-core-01', slug='shop', domain=HOST)))
        staging_host = f'reference-stage-{source}.apps.example'
        with self.assertRaisesRegex(ControlError, 'staging namespace'):
            releases.production_hostnames({'domain': staging_host}, 'shop')
        with patch('releases.capacity', return_value={'total': 1 << 30, 'used': 1000 << 20, 'free': 24 << 20,
                                                       'reserved': 0, 'at': 0}):
            cases.append(('capacity', self.h.request('release_plan', instance=source, server=PROD, slug='shop', domain=HOST)))
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE deployments SET status='failed' WHERE instance=? AND kind='deploy'", (source,))
        cases.append(('staging', self.h.request('release_plan', instance=source, server=PROD, slug='shop', domain=HOST)))
        for key, view in cases:
            with self.subTest(key=key):
                self.assertFalse(view['ready'])
                self.assertEqual([key], [item['key'] for item in view['checks'] if not item['ok']][:1] if key != 'server' else
                                 [item['key'] for item in view['checks'] if item['key'] == 'server' and not item['ok']])
        self.assertEqual([], self.jobs('provision'))

    def test_failed_tls_never_activates_and_releases_the_lock(self):
        staged = self.staged()
        view, made = self.promote(staged['instance'])
        self.pump(3)
        self.report_prod('app-shop')
        self.results['dns-check'] = {'ready': True, 'dns': {HOST: {'ready': True, 'addresses': ['192.0.2.88']}}}
        self.healthy(certificate='invalid', status=0)
        self.pump(40)
        plan = self.plan(made['release'])
        self.assertEqual('failed', plan['state'])
        self.assertIn('was not activated', plan['detail'])
        self.assertEqual([], self.jobs('go-live'))
        with self.h.executor.store.connection() as db:
            self.assertIsNone(db.execute('SELECT lock FROM production_releases WHERE id=?', (made['release'],)).fetchone()[0])

    def test_dns_pointing_elsewhere_keeps_the_release_waiting_not_active(self):
        staged = self.staged()
        _, made = self.promote(staged['instance'])
        self.pump(3)
        self.report_prod('app-shop')
        self.results['dns-check'] = {'ready': False, 'dns': {HOST: {'ready': False, 'addresses': ['203.0.113.9']}}}
        self.healthy()
        self.pump(6)
        plan = self.plan(made['release'])
        self.assertEqual(('running', 'running'), (plan['state'], plan['steps'][1]['status']))
        self.assertIn('dns: running', plan['steps'][1]['detail'])
        self.assertEqual([], self.jobs('go-live'))

    # Updates, failures and rollback --------------------------------------------------------------------------------

    def test_update_is_stop_first_health_gated_and_rolls_back_automatically_when_unhealthy(self):
        staged, first = self.live()
        self.stage_newer(staged)
        prod_app = first['application']
        view = self.h.request('release_plan', instance=staged['instance'], target=prod_app)
        self.assertTrue(view['ready'], view['checks'])
        self.assertNotIn('capacity', [item['key'] for item in view['checks']])
        self.calls.clear()
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{NEWER}', 'detail': 'Updated'}
        made = self.h.request('release-promote', instance=staged['instance'], target=prod_app, confirmation=view['phrase'])
        self.assertEqual('update', made['kind'])
        self.pump(2)
        upgrade = next(command for action, command in self.calls if action == 'upgrade')
        self.assertEqual((NEWER, False), (upgrade['args']['manifest']['version'], upgrade['args']['rollback']))
        self.healthy(status=502)
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{REVISION}', 'detail': 'Rolled back'}
        self.pump(30)
        plan = self.plan(made['release'])
        self.assertEqual('rolled back', plan['state'], plan)
        self.assertEqual(['done', 'done', 'failed', 'done'], [item['status'] for item in plan['steps']])
        upgrades = [command['args'] for action, command in self.calls if action == 'upgrade']
        self.assertEqual([(NEWER, False), (REVISION, True)], [(item['manifest']['version'], item['rollback']) for item in upgrades])
        app = self.h.request('app', instance=prod_app)['app']
        self.assertEqual((REVISION, 'active'), (app['version'], app['status']))

    def test_healthy_update_then_operator_rollback_to_a_release_production_ran(self):
        staged, first = self.live()
        self.stage_newer(staged)
        prod_app = first['application']
        view = self.h.request('release_plan', instance=staged['instance'], target=prod_app)
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{NEWER}', 'detail': 'Updated'}
        made = self.h.request('release-promote', instance=staged['instance'], target=prod_app, confirmation=view['phrase'])
        self.healthy()
        self.pump()
        self.assertEqual('active', self.plan(made['release'])['state'])
        self.assertEqual(NEWER, self.h.request('app', instance=prod_app)['app']['version'])
        with self.assertRaisesRegex(ControlError, 'production release'):
            self.h.request('app-rollback', instance=prod_app, confirmation='ROLL BACK app-shop')
        with self.assertRaisesRegex(ControlError, f'Type ROLL BACK app-shop TO {REVISION[:12]}'):
            self.h.request('release-rollback', instance=prod_app)
        self.calls.clear()
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{REVISION}', 'detail': 'Rolled back'}
        back = self.h.request('release-rollback', instance=prod_app, confirmation=f'ROLL BACK app-shop TO {REVISION[:12]}')
        self.pump()
        self.assertEqual('active', self.plan(back['release'])['state'])
        upgrade = next(command for action, command in self.calls if action == 'upgrade')
        self.assertEqual((REVISION, True), (upgrade['args']['manifest']['version'], upgrade['args']['rollback']))
        self.assertEqual(REVISION, self.h.request('app', instance=prod_app)['app']['version'])

    def test_failed_startup_reports_the_restored_release_and_frees_the_lock(self):
        staged, first = self.live()
        self.stage_newer(staged)
        view = self.h.request('release_plan', instance=staged['instance'], target=first['application'])
        self.results['upgrade'] = ControlError('The update failed before any migration and ' + REVISION +
                                               ' is running again, its configuration verified: exit 1')
        made = self.h.request('release-promote', instance=staged['instance'], target=first['application'],
                              confirmation=view['phrase'])
        self.pump(4)
        plan = self.plan(made['release'])
        self.assertEqual('failed', plan['state'])
        self.assertIn('restored the previous release', plan['detail'])
        self.assertEqual(REVISION, self.h.request('app', instance=first['application'])['app']['version'])
        self.assertTrue(self.h.request('release_plan', instance=staged['instance'], target=first['application'])['ready'])

    def test_lost_agent_response_needs_review_holds_the_lock_and_is_never_retried(self):
        staged, first = self.live()
        self.stage_newer(staged)
        view = self.h.request('release_plan', instance=staged['instance'], target=first['application'])
        made = self.h.request('release-promote', instance=staged['instance'], target=first['application'],
                              confirmation=view['phrase'])
        releases.pump(self.h.executor)
        job = self.plan(made['release'])['job']
        with self.h.executor.store.connection(write=True) as db:  # What the fleet sweep records for a silent agent.
            db.execute("UPDATE jobs SET status='needs review', detail='The agent stopped reporting progress.' WHERE id=?", (job,))
        self.pump(4)
        plan = self.plan(made['release'])
        self.assertEqual('needs review', plan['state'])
        self.assertEqual(1, len(self.jobs('upgrade')), 'an unknown outcome is never retried')
        blocked = self.h.request('release_plan', instance=staged['instance'], target=first['application'])
        self.assertIn('exclusive', [item['key'] for item in blocked['checks'] if not item['ok']])
        with self.assertRaisesRegex(ControlError, 'Type RESOLVED app-shop'):
            self.h.request('release-resolve', release=made['release'], note='checked')
        self.h.request('release-resolve', release=made['release'], confirmation='RESOLVED app-shop',
                       note='Server checked: previous release running')
        self.assertIn('exclusive', [item['key'] for item in self.h.request(
            'release_plan', instance=staged['instance'], target=first['application'])['checks'] if not item['ok']],
            'the job itself still awaits the existing acknowledgement')
        self.h.request('acknowledge', id=job)
        self.assertNotIn('exclusive', [item['key'] for item in self.h.request(
            'release_plan', instance=staged['instance'], target=first['application'])['checks'] if not item['ok']])

    def test_controller_restart_and_stale_writers_cannot_duplicate_work(self):
        staged = self.staged()
        _, made = self.promote(staged['instance'])
        for _ in range(3):  # Pumps repeated before any job runs, as after a restart mid-plan.
            applications.pump(self.h.executor)
            releases.pump(self.h.executor)
        self.assertEqual(1, len(self.jobs('provision')))
        with self.h.executor.store.connection() as db:
            first, second = releases.load(db, made['release']), releases.load(db, made['release'])
        with self.h.executor.store.connection(write=True) as db:
            releases.save(db, first, detail='one writer')
            with self.assertRaises(releases.Stale):
                releases.save(db, second, state='failed', detail='a stale writer')
        self.assertEqual('running', self.plan(made['release'])['state'])

    def test_generic_routes_cannot_bypass_a_production_release(self):
        _, first = self.live()
        app = first['application']
        for route, fields in (('app-update', {'version': REVISION}), ('app-rollback', {'confirmation': 'ROLL BACK app-shop'}),
                              ('repository-update', {'review': 'x' * 16, 'confirmation': 'UPDATE app-shop'})):
            with self.subTest(route=route), self.assertRaises(ControlError):
                self.h.request(route, instance=app, **fields)
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE instances SET status='staged' WHERE id=?", (app,))
        with self.assertRaisesRegex(ControlError, 'production release'):
            self.h.request('app-go-live', instance=app, confirmation='GO LIVE app-shop')

    def test_pages_show_preflight_progress_and_rollback_without_scripts_or_secrets(self):
        import console
        import pages_apps
        import pages_releases
        staged, first = self.live()
        source_page = pages_apps.app_page(self.h.request('app', instance=staged['instance']), 'csrf', True)
        self.assertIn(f'/applications/{staged["instance"]}/promote', source_page)
        preview = self.h.request('release_plan', instance=staged['instance'], server=PROD, slug='shop2',
                                 domain='shop2.northwind.example', preview=True)
        self.assertTrue(preview['ready'], preview['checks'])
        page = pages_releases.promote_page(preview, 'csrf', {'domain': HOST})
        self.assertIn('Promote to production', page)
        self.assertIn(preview['phrase'], page)
        self.assertIn('Recommended for this release', page)
        self.assertNotIn('<script', page)
        self.assertNotIn('style=', page)
        self.assertTrue(console.allowed('release-promote', {'instance': 'x', 'env.API_KEY': 'v', 'confirmation': 'x'}))
        self.assertFalse(console.allowed('release-promote', {'instance': 'x', 'gate': 'on'}))
        self.assertTrue('env.API_KEY'.startswith(console.SECRET_FIELDS), 'failed forms never echo runtime values')
        app_page = pages_apps.app_page(self.h.request('app', instance=first['application']), 'csrf', True)
        self.assertIn('Production releases', app_page)
        self.assertNotIn('Deploy a new commit', app_page)
        release = self.h.request('release', release=first['release'])
        shown = pages_releases.release_page(release, 'csrf', True)
        self.assertIn('Live', shown)
        listing = pages_releases.releases_page(self.h.request('releases'))
        self.assertIn('Production capacity', listing)
        self.assertIn('app-shop', listing)
        hostile = dict(release['release'], project='<img src=x onerror=alert(1)>', detail='<b>x</b>')
        self.assertNotIn('<img src=x', pages_releases.release_page({'release': hostile}, 'csrf', True))

    def test_releases_view_hides_actors_from_viewers(self):
        _, first = self.live()
        rows = self.h.request('releases', auth=testkit.VIEW)['releases']
        self.assertEqual([''], [row['actor'] for row in rows])
        self.assertNotIn('lock', rows[0])
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('release_plan', auth=testkit.VIEW, instance=first['application'])


class ReleaseAgentTests(unittest.TestCase):
    """The agent side of a production repository release: opt-in, never gated, always limited and isolated."""

    def manifest(self):
        from test_repositories import reference
        return package.validate(reference.release('kingnazz/vlyntro-deploy', REVISION, RUN, REF_IMAGE)['manifest'])

    def test_instance_flag_is_production_only_and_exclusive_with_staging(self):
        manifest = self.manifest()
        base = {'project': 'app-shop', 'hostnames': {'app': HOST}}
        package.check_instance(manifest, {**base, 'profile': 'production', 'repository_release': True})
        for bad in ({'profile': 'demo', 'repository_release': True},
                    {'profile': 'production', 'repository_release': True, 'repository_stage': True},
                    {'profile': 'production', 'repository_release': 'yes'}):
            with self.subTest(bad=bad), self.assertRaises(ControlError):
                package.check_instance(manifest, {**base, **bad})
        rendered = package.render(manifest, {**base, 'profile': 'production', 'repository_release': True}, 'edge-app-shop')
        self.assertIn('platform: "linux/amd64"', rendered)
        self.assertIn('read_only: true', rendered)
        self.assertNotIn('docker.sock', rendered)

    def test_policy_opt_in_requires_caddy(self):
        with self.assertRaisesRegex(ValueError, 'repository_release'):
            instances.check_section({'packages': {'root': '/srv/vlyntro', 'registries': ['ghcr.io/kingnazz/'],
                                                  'repository_release': True}})
        with self.assertRaisesRegex(ValueError, 'repository_release'):
            instances.check_section({'packages': {'root': '/srv/vlyntro', 'registries': ['ghcr.io/kingnazz/'],
                                                  'caddy': {'container': 'proxy', 'sites': '/srv/sites'},
                                                  'repository_release': 'yes'}})

    def test_release_without_production_limits_runs_with_its_staging_limits(self):
        service = self.manifest()['services']['web']
        limits = instances.profile_limits(service, {'profile': 'production', 'repository_release': True})
        self.assertEqual(service['resources']['demo'], limits)
        self.assertIsNone(instances.profile_limits(service, {'profile': 'production'}))

    def test_release_edge_network_must_belong_to_the_project_and_proxy(self):
        project = 'app-shop'
        inspection = [b'false', b'{"foreign":{"Name":"app-other-web-1"}}', project.encode()]
        with patch('runtime.docker', side_effect=inspection), patch('runtime.mutate') as mutate:
            with self.assertRaisesRegex(ControlError, 'release edge network is not isolated'):
                instances.edge({'caddy': {'container': 'proxy'}}, project, 'production', repository_release=True)
        mutate.assert_not_called()
        inspection = [b'false', b'{"proxy":{"Name":"proxy"}}', project.encode()]
        with patch('runtime.docker', side_effect=inspection), patch('runtime.mutate') as mutate:
            self.assertEqual(instances.EDGE_PREFIX + project, instances.edge({'caddy': {'container': 'proxy'}}, project, 'production', repository_release=True))
        mutate.assert_not_called()

    def test_provision_refuses_a_release_on_a_server_that_did_not_opt_in_or_with_a_gate(self):
        manifest = self.manifest()
        agent = type('Agent', (), {})()
        for section, args in (({'repository_release': False}, {}), ({'repository_release': True}, {'gate': True}),
                              ({'repository_release': True, 'caddy': None}, {})):
            policy = {'packages': {'root': '/nonexistent', 'prefixes': ['app-'], 'registries': ['ghcr.io/kingnazz/'],
                                   'caddy': {'container': 'proxy', 'sites': '/nonexistent'}, 'max_projects': 5, **section}}
            agent.policy = lambda policy=policy: policy
            command = {'project': 'app-shop', 'job': 'j' * 32,
                       'args': {'manifest': manifest, 'instance': {'profile': 'production', 'repository_release': True,
                                                                   'hostnames': {'app': HOST}}, **args}}
            with self.subTest(section=section, args=args), self.assertRaisesRegex(ControlError, 'unavailable on this server'):
                instances.provision(agent, command, {})


if __name__ == '__main__':
    unittest.main()


# The repository tests this suite builds on run in their own module, not again here.
for _name in dir(test_repositories.RepositoryTests):
    if _name.startswith('test_') and _name not in ReleaseTests.__dict__:
        setattr(ReleaseTests, _name, None)
