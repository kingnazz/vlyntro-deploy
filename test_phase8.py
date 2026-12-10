"""Phase 8: reviewed repository applications with data (PostgreSQL, migrations, workers, volumes).

The first half checks the shapes the controller and the agent accept; the second runs stateful releases through the real
controller, signed delivery and in-process agents, with agent actions patched as in test_releases.
"""
import json
import re
import unittest
from unittest.mock import patch

import appspec
import applications
import backup_agent
import backups
import instances
import package
import pages_apps
import pages_releases
import releases
import repositories
import resources
from control import ControlError
from test_releases import HOST, NEWER, NEWER_IMAGE, PROD, ReleaseTests
import test_repositories
from test_repositories import APP_ROOT, REF_IMAGE, REVISION, RUN, SOURCE, STATIC_IMAGE, GitHubRelease, reference

SPEC = {'schema': 'vlyntro.app/v1', 'database': {'engine': 'postgres', 'version': '17'},
        'migrate': {'command': ['node', 'scripts/migrate.js'], 'timeout': 300},
        'worker': {'command': ['node', 'worker.js']}, 'volumes': {'uploads': '/data/uploads'},
        'env': {'SMTP_URL': {'label': 'SMTP server', 'required': True}}}
# The live releases below supply no runtime values at promotion, so their one setting is optional.
LIVE_SPEC = {**SPEC, 'env': {'SMTP_URL': {'label': 'SMTP server'}}}
BACKUP_POINT = 'f' * 64
UPGRADE_POINT = '9' * 64
RESTORE_POINT = '8' * 64


def raw(spec=None, **changes):
    return json.dumps({**(SPEC if spec is None else spec), **changes}).encode()


def base_release(revision=REVISION, image=REF_IMAGE):
    return reference.release(SOURCE, revision, RUN, image)['manifest']


def stateful(spec=None, revision=REVISION, image=REF_IMAGE):
    return repositories.release_manifest(SOURCE, revision, image, base_release(revision, image), 'nextjs',
                                         appspec.parse(raw(spec)))


class SpecTests(unittest.TestCase):
    def test_a_full_spec_becomes_a_reviewed_release_with_a_pinned_private_database(self):
        manifest = stateful()
        self.assertEqual({'engine': 'postgres', 'image': package.POSTGRES['17'], 'name': 'app', 'user': 'app'}, manifest['database'])
        self.assertEqual({'value': '{db.url}'}, manifest['env']['DATABASE_URL'])
        self.assertEqual({'migrate'}, set(manifest['jobs']))
        self.assertEqual(['node', 'scripts/migrate.js'], manifest['jobs']['migrate']['command'])
        worker = manifest['services']['worker']
        self.assertEqual((['NONE'], True, True, 'web'), (worker['healthcheck'], worker['singleton'], worker['read_only'], worker['image']))
        self.assertEqual({'uploads': '/data/uploads'}, manifest['services']['web']['volumes'])
        self.assertEqual({'uploads': {'class': 'customer'}}, manifest['volumes'])
        smtp = manifest['env']['SMTP_URL']
        self.assertEqual((True, True, True), (smtp['supply'], smtp['required'], smtp['secret']))
        self.assertEqual({'database': 'PostgreSQL 17', 'migrate': 'node scripts/migrate.js', 'worker': 'node worker.js',
                          'volumes': {'uploads': '/data/uploads'}, 'stateful': True}, appspec.summary(manifest))

    def test_no_file_or_an_empty_spec_keeps_the_stateless_release(self):
        plain = repositories.release_manifest(SOURCE, REVISION, REF_IMAGE, base_release(), 'nextjs', None)
        self.assertFalse(appspec.summary(plain)['stateful'])
        only_env = stateful({'schema': 'vlyntro.app/v1', 'env': {'API_KEY': {}}})
        self.assertFalse(appspec.summary(only_env)['stateful'])
        self.assertNotIn('database', only_env)
        self.assertTrue(only_env['env']['API_KEY']['secret'])

    def test_the_file_cannot_choose_images_ports_hosts_privileges_or_build_time_values(self):
        cases = (
            ({'image': 'postgres:latest'}, 'unsupported keys'),
            ({'schema': 'vlyntro.app/v2'}, 'schema must be'),
            ({'database': {'engine': 'mysql', 'version': '8'}}, 'postgres'),
            ({'database': {'engine': 'postgres', 'version': '13'}}, 'version must be one of'),
            ({'database': {'engine': 'postgres', 'version': '17', 'image': 'evil'}}, 'postgres'),
            ({'migrate': None}, 'needs a migrate command'),
            ({'database': None}, 'needs a database'),
            ({'migrate': {'command': 'node migrate.js'}}, 'list of 1-32'),
            ({'migrate': {'command': ['node', '{db.password}']}}, 'without braces'),
            ({'migrate': {'command': ['sh', '-c', 'x\ny']}}, 'control characters'),
            ({'migrate': {'command': ['x'], 'timeout': 99999}}, '10-3600'),
            ({'migrate': {'command': ['x'], 'timeout': True}}, '10-3600'),
            ({'worker': {'command': ['x'], 'port': 22}}, 'worker must be'),
            ({'volumes': {'root': '/'}}, 'under /data|at /data'),
            ({'volumes': {'etc': '/data/../etc'}}, 'at /data'),
            ({'volumes': {'a': '/data/x', 'b': '/data/x/y'}}, 'overlaps'),
            ({'volumes': {'database': '/data/db'}}, 'short lowercase key'),
            ({'volumes': {f'v{index}': f'/data/v{index}' for index in range(5)}}, 'up to 4'),
            ({'env': {'DATABASE_URL': {}}}, 'cannot be a runtime setting'),
            ({'env': {'NEXT_PUBLIC_KEY': {}}}, 'browser bundle'),
            ({'env': {'X': {'value': 'from-repo'}}}, 'may have label'),
            ({'env': {'X': {'label': '<script>'}}}, 'short plain text'),
            ({'env': {'X': {'required': 'yes'}}}, 'true or false'),
        )
        for change, error in cases:
            with self.subTest(change=change), self.assertRaisesRegex(ControlError, error):
                appspec.parse(raw(**change))
        for data, error in ((b'[]', 'JSON object'), (b'{', 'not valid JSON'), (b' ' * (appspec.MAX_BYTES + 1), 'at most')):
            with self.subTest(data=data[:8]), self.assertRaisesRegex(ControlError, error):
                appspec.parse(data)

    def test_a_node_server_keeps_a_database_worker_and_volumes_like_nextjs(self):
        node = test_repositories.node_reference.release(SOURCE, REVISION, RUN, test_repositories.NODE_IMAGE)['manifest']
        manifest = repositories.release_manifest(SOURCE, REVISION, test_repositories.NODE_IMAGE, node, 'node',
                                                 appspec.parse(raw(LIVE_SPEC)))
        self.assertEqual(('postgres', {'migrate'}, {'web', 'worker'}, {'uploads': '/data/uploads'}),
                         (manifest['database']['engine'], set(manifest['jobs']), set(manifest['services']),
                          manifest['services']['web']['volumes']))
        self.assertEqual({'DATABASE_URL', 'SMTP_URL'}, set(manifest['env']))
        self.assertEqual(3000, manifest['services']['web']['port'])

    def test_a_static_site_cannot_have_data_or_runtime_settings(self):
        static = test_repositories.static_reference.release(SOURCE, REVISION, RUN, STATIC_IMAGE)['manifest']
        for spec in (SPEC, {'schema': 'vlyntro.app/v1', 'env': {'API_KEY': {}}},
                     {'schema': 'vlyntro.app/v1', 'volumes': {'files': '/data/files'}}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ControlError, 'static site'):
                repositories.release_manifest(SOURCE, REVISION, STATIC_IMAGE, static, 'static', appspec.parse(raw(spec)))


class ReviewedShapeTests(unittest.TestCase):
    """The agent repeats check_reviewed before it runs anything, so a forged manifest is refused on the server too."""

    def forged(self, change):
        manifest = json.loads(json.dumps(stateful()))
        change(manifest)
        return manifest

    def test_check_reviewed_refuses_every_widening(self):
        def tamper(path, value):
            def apply(manifest):
                target = manifest
                for key in path[:-1]:
                    target = target[key]
                if value is KeyError:
                    del target[path[-1]]
                else:
                    target[path[-1]] = value
            return apply
        cases = {
            'unpinned database': tamper(('database', 'image'), 'postgres:17'),
            'other database user': tamper(('database', 'user'), 'postgres'),
            'second image': tamper(('images', 'tool'), REF_IMAGE),
            'third service': tamper(('services', 'cron'), {'image': 'web', 'read_only': True}),
            'writable worker': tamper(('services', 'worker', 'read_only'), False),
            'served worker': tamper(('services', 'worker', 'port'), 8080),
            'unlimited worker': tamper(('services', 'worker', 'resources'), {}),
            'worker tmpfs': tamper(('services', 'worker', 'tmpfs'), ['/tmp']),
            'mount outside /data': tamper(('services', 'web', 'volumes', 'uploads'), '/app'),
            'migration env': tamper(('jobs', 'migrate', 'env'), {'X': {'value': 'y'}}),
            'seed job': tamper(('jobs', 'seed-demo'), {'image': 'web', 'command': ['x']}),
            'no DATABASE_URL': tamper(('env', 'DATABASE_URL'), KeyError),
            'cache volume': tamper(('volumes', 'uploads'), {'class': 'cache'}),
            'served publicly elsewhere': tamper(('public', 'service'), 'worker'),
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises((ControlError, ValueError, KeyError, TypeError)):
                package.check_reviewed(package.validate(self.forged(change)))

    def test_jobs_without_a_database_are_refused(self):
        manifest = repositories.release_manifest(SOURCE, REVISION, REF_IMAGE, base_release(), 'nextjs', None)
        manifest = {**manifest, 'jobs': {'migrate': {'image': 'web', 'command': ['x'], 'timeout': 60}}}
        with self.assertRaisesRegex(ControlError, 'needs a declared database'):
            package.check_reviewed(package.validate(manifest))

    def test_updates_never_drop_the_database_its_major_version_or_volumes(self):
        current = stateful()
        package.compatible(current, stateful())
        plain = repositories.release_manifest(SOURCE, NEWER, REF_IMAGE, base_release(NEWER), 'nextjs', None)
        with self.assertRaisesRegex(ControlError, 'remove the application’s database'):
            package.compatible(current, plain)
        with self.assertRaisesRegex(ControlError, 'PostgreSQL 17 cannot change to 16'):
            package.compatible(current, stateful({**SPEC, 'database': {'engine': 'postgres', 'version': '16'}}))
        with self.assertRaisesRegex(ControlError, 'orphan data volumes: uploads'):
            package.compatible(current, stateful({**SPEC, 'volumes': {'files': '/data/files'}}))
        package.compatible(plain, current)  # Adding a database to a stateless app is allowed.


class RenderTests(unittest.TestCase):
    INSTANCE = {'profile': 'production', 'project': 'app-shop', 'repository_release': True, 'hostnames': {'app': HOST}}

    def test_the_database_is_private_and_jobs_are_limited(self):
        text = package.render(stateful(), self.INSTANCE, 'vlyntro-edge-app-shop')
        blocks = dict(re.findall(r'(?m)^  ([a-z][a-z0-9-]*):\n((?:    .*\n)+)', text))
        self.assertIn(package.POSTGRES['17'], blocks['db'])
        self.assertIn('networks:\n      private: {}\n    volumes', blocks['db'])  # The internal network only.
        self.assertNotIn('ports', text)
        self.assertNotIn('edge', blocks['worker'])
        for expected in ('platform: "linux/amd64"', 'cpus: 0.5', f'mem_limit: {512 * 1024 ** 2}', 'pids_limit: 256'):
            self.assertIn(expected, blocks['job-migrate'])
        self.assertIn('read_only: true', blocks['worker'])
        self.assertIn('  private: {internal: true}', text)

    def test_a_staged_release_keeps_its_worker_stopped(self):
        text = package.render(stateful(), {**self.INSTANCE, 'activation': 'staged'}, 'vlyntro-edge-app-shop')
        worker = re.search(r'(?m)^  worker:\n((?:    .*\n)+)', text)[1]
        self.assertIn('scale: 0', worker)

    def test_resource_overrides_round_trip_and_new_services_get_defaults(self):
        spec = {'web': {'cpus': 1.0, 'cpu_shares': None, 'mem_limit': 768 * 1024 ** 2, 'mem_reservation': None, 'pids_limit': 300},
                'db': {**package.DATABASE_LIMITS}}
        self.assertEqual(spec, resources.parse_rendered(resources.render(spec)))
        # Lines it does not know are never adopted: the service is listed without limits, as the file has it.
        self.assertEqual({'web': dict.fromkeys(resources.FIELDS)},
                         resources.parse_rendered('services:\n  web:\n    privileged: true\n'))


class AgentTests(unittest.TestCase):
    INSTANCE = {'profile': 'production', 'project': 'app-shop', 'repository_release': True, 'hostnames': {'app': HOST}}

    def agent(self, section):
        return type('Agent', (), {'policy': lambda self: {'packages': section}})()

    def test_provision_refuses_a_forged_unreviewed_shape(self):
        forged = json.loads(json.dumps(stateful()))
        forged['database']['image'] = 'postgres:17@sha256:' + '0' * 64
        section = {'root': '/nonexistent', 'prefixes': ['app-'], 'registries': ['ghcr.io/kingnazz/'], 'repository_release': True,
                   'caddy': {'container': 'proxy', 'sites': '/nonexistent'}, 'max_projects': 5}
        command = {'project': 'app-shop', 'job': 'j' * 32, 'args': {'manifest': forged, 'instance': dict(self.INSTANCE)}}
        with self.assertRaisesRegex(ControlError, 'PostgreSQL versions Deploy supports'):
            instances.provision(self.agent(section), command, {})

    def test_upgrade_refuses_dropping_the_database(self):
        current = stateful()
        plain = repositories.release_manifest(SOURCE, NEWER, NEWER_IMAGE, base_release(NEWER, NEWER_IMAGE), 'nextjs', None)
        section = {'root': '/nonexistent', 'repository_release': True, 'registries': ['ghcr.io/kingnazz/']}
        with patch('instances.load', return_value=(None, current, dict(self.INSTANCE), {})), \
                patch('instances.ensure_images') as pulled, self.assertRaisesRegex(ControlError, 'remove the application’s database'):
            instances.upgrade(self.agent(section), {'project': 'app-shop', 'job': 'j' * 32, 'args': {'manifest': plain}}, {})
        pulled.assert_not_called()

    def rotation(self, start_fails=0):
        manifest = stateful()
        generated = {'__db_password': 'a' * 64}
        calls, starts = [], []

        def docker(*args, **kwargs):
            calls.append((args, kwargs.get('input'), kwargs.get('extra_env')))
            return b''

        def start(section, project, manifest):
            starts.append(1)
            if len(starts) <= start_fails:
                raise ControlError('web did not become healthy')

        patches = [patch('instances.load', return_value=(None, manifest, dict(self.INSTANCE), generated)),
                   patch('instances.runtime.docker', side_effect=docker), patch('instances.render_files'),
                   patch('instances.remember'), patch('instances.fingerprint'), patch('instances.start', side_effect=start)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        command = {'project': 'app-shop', 'job': 'j' * 32, 'args': {'rotate_database': True}}
        return calls, lambda: instances.configure(self.agent({'root': '/nonexistent'}), command, {})

    def test_rotation_sets_the_password_without_putting_it_on_a_command_line(self):
        calls, run = self.rotation()
        self.assertTrue(run()['rotated'])
        (args, stdin, env), = calls
        self.assertEqual(('exec', '-T', 'db', 'sh', '-c', instances.ROTATE_SCRIPT, 'sh', 'app', 'app'), args[-9:])
        password = stdin.decode().removesuffix('\n')
        self.assertRegex(password, r'^[0-9a-f]{64}$')
        self.assertNotEqual('a' * 64, password)
        self.assertIsNone(env)
        self.assertFalse(any(password in part for part in args))
        self.assertIn('\\getenv password', instances.ROTATE_SCRIPT)

    def test_rotation_puts_the_previous_password_back_when_the_app_does_not_start(self):
        calls, run = self.rotation(start_fails=1)
        with self.assertRaisesRegex(ControlError, 'previous ones were put back'):
            run()
        self.assertEqual(('a' * 64 + '\n').encode(), calls[-1][1])

    def test_rotation_reports_an_unknown_outcome_when_the_revert_also_fails(self):
        _, run = self.rotation(start_fails=2)
        with self.assertRaisesRegex(Exception, 'could not be restored') as caught:
            run()
        self.assertEqual('OutcomeUnknown', type(caught.exception).__name__)


class ServiceLogTests(unittest.TestCase):
    RULE = {'logs': True, 'service': 'web', 'services': ['web', 'worker', 'db']}

    def test_logs_name_only_the_project_s_own_services(self):
        import agent as agent_module
        import runtime
        with patch('runtime.container_id', side_effect=lambda project, service: f'{project}-{service}') as found, \
                patch('runtime.docker', return_value=b'line\n'):
            self.assertEqual('worker', agent_module.logs_action(None, {'project': 'app-shop', 'args': {'service': 'worker'}},
                                                               self.RULE)['service'])
            found.assert_called_with('app-shop', 'worker')
            self.assertEqual('web', agent_module.logs_action(None, {'project': 'app-shop', 'args': {}}, self.RULE)['service'])
            for bad in ('caddy', '../web', 'vlyntro-deploy'):
                with self.subTest(bad), self.assertRaisesRegex(ControlError, 'not part of the project'):
                    runtime.service_logs('app-shop', self.RULE, bad)
            with self.assertRaisesRegex(ControlError, 'not valid'):
                agent_module.logs_action(None, {'project': 'app-shop', 'args': {'service': ['db']}}, self.RULE)


class StatefulRelease(GitHubRelease):
    """The same approved publisher, with vlyntro.json at the reviewed commit."""

    def __init__(self, *args, spec=None, **kwargs):
        self.spec = raw(LIVE_SPEC if spec is None else spec)
        super().__init__(*args, **kwargs)

    def transport(self, method, url, token, body=None):
        if url.split('?')[0].endswith(f'/repos/{SOURCE}/contents/{APP_ROOT}/vlyntro.json') and self.spec is not None:
            self.calls.append((method, f'/contents/{APP_ROOT}/vlyntro.json', {}))
            return self.content(self.spec)
        return super().transport(method, url, token, body)


class StatefulReleaseTests(ReleaseTests):
    def setUp(self):
        super().setUp()
        self.use(StatefulRelease())
        for action in ('backup-offsite', 'restore-test', 'restore-offsite'):
            self.prod.actions[action] = self.fake(action)
        with self.h.executor.store.connection(write=True) as db:
            caps = json.loads(db.execute('SELECT capabilities FROM telemetry WHERE server=?', (PROD,)).fetchone()[0])
            caps['backup'] = True
            db.execute('UPDATE telemetry SET capabilities=? WHERE server=?', (json.dumps(caps), PROD))
        self.results['backup-offsite'] = {'snapshot': BACKUP_POINT, 'detail': 'Backed up',
                                          'recovery_point': {'snapshot': BACKUP_POINT, 'kind': 'manual', 'seconds': 2}}
        self.results['restore-test'] = {'passed': True, 'seconds': 3, 'detail': 'Restored',
                                        'checks': [{'check': 'database', 'ok': True, 'detail': '12 tables'}]}
        # The agent's own safety point before a protected action (restic itself is covered in test_backups).
        points = {'upgrade': UPGRADE_POINT, 'restore-offsite': RESTORE_POINT}
        take = patch('backup_agent.take', side_effect=lambda agent, command, kind, field: {
            'snapshot': points.get(command['action'], 'e' * 64), 'kind': kind, 'seconds': 1, 'detail': 'taken'})
        take.start()
        self.addCleanup(take.stop)

    def report_prod(self, project):
        super().report_prod(project)
        with self.h.executor.store.connection(write=True) as db:
            reported = json.loads(db.execute('SELECT policy FROM telemetry WHERE server=?', (PROD,)).fetchone()[0])
            reported[project]['actions'] += ['backup-offsite', 'restore-test', 'restore-offsite']
            db.execute('UPDATE telemetry SET policy=? WHERE server=?', (json.dumps(reported), PROD))

    def protect(self, project):
        """The application's off-host repository, as backup-setup leaves it, with Deploy's backup settings saved."""
        with patch('backups.registrar', return_value={'user': 'maintenance'}):
            self.h.request('backup-settings', servers_url='https://nas.example.ts.net:8000',
                           maintenance_url='https://nas.example.ts.net:8001', registrar_url='https://nas.example.ts.net:8002',
                           restic_image='restic/restic@sha256:' + 'b' * 64)
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES (?, ?, 'r-shop', ?, ?, 'active', 0)",
                       (PROD, project, backups.seal(self.h.executor, 'p' * 43, 'rest:r-shop'),
                        backups.seal(self.h.executor, 'z' * 43, 'repo:r-shop')))

    def updated(self, staged, first):
        """A newer stateful release staged and promoted over the live one, through protect and upgrade."""
        self.stage_newer(staged)
        self.protect(self.app(first)['project'])
        self.calls.clear()
        view = self.h.request('release_plan', instance=staged['instance'], target=first['application'])
        self.assertTrue(view['ready'], view['checks'])
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{NEWER}', 'detail': 'Updated'}
        made = self.h.request('release-promote', instance=staged['instance'], target=first['application'],
                              confirmation=view['phrase'])
        self.assertEqual('update', made['kind'])
        return view, made

    def app(self, first):
        return self.h.request('app', instance=first['application'])['app']

    def test_review_reads_vlyntro_json_at_the_reviewed_commit(self):
        review = self.review()
        paths = [(path, query) for _, path, query in self.git.calls if path.endswith('vlyntro.json')]
        self.assertTrue(paths)
        view = self.h.request('repository_review', review=review['review'])
        self.assertEqual('PostgreSQL 17', view['data']['database'])
        page = pages_apps.repository_confirm(view, 'csrf', {})
        for words in ('PostgreSQL 17, 1 data volume and a background worker', 'node scripts/migrate.js', 'node worker.js'):
            self.assertIn(words, page)
        self.git.spec = raw(database={'engine': 'postgres', 'version': '12'})
        with self.assertRaisesRegex(ControlError, 'vlyntro.json: database.version'):
            self.review()

    def test_promotion_needs_off_host_backups_on_the_server(self):
        staged = self.staged()
        with self.h.executor.store.connection(write=True) as db:
            caps = json.loads(db.execute('SELECT capabilities FROM telemetry WHERE server=?', (PROD,)).fetchone()[0])
            caps['backup'] = False
            db.execute('UPDATE telemetry SET capabilities=? WHERE server=?', (json.dumps(caps), PROD))
        view = self.h.request('release_plan', instance=staged['instance'], server=PROD, slug='shop', domain=HOST)
        data = next(item for item in view['checks'] if item['key'] == 'data')
        self.assertFalse(data['ok'])
        self.assertIn('off-host backups', data['detail'])
        self.assertFalse(view['ready'])
        self.assertTrue(view['shape']['stateful'])

    def test_update_backs_up_proves_the_restore_then_migrates_and_remembers_the_point(self):
        staged, first = self.live()
        self.assertEqual('active', self.plan(first['release'])['state'])
        _, made = self.updated(staged, first)
        self.healthy()
        self.pump(12)
        plan = self.plan(made['release'])
        self.assertEqual('active', plan['state'], plan)
        self.assertEqual(['preflight', 'protect', 'upgrade', 'verify'], [item['key'] for item in plan['steps']])
        order = [action for action, _ in self.calls if action in ('backup-offsite', 'restore-test', 'upgrade')]
        self.assertEqual(['backup-offsite', 'restore-test', 'upgrade'], order)
        backup = next(command for action, command in self.calls if action == 'backup-offsite')
        self.assertIn(backup['args']['kind'], backup_agent.KINDS)  # The agent refuses any other kind.
        test = next(command for action, command in self.calls if action == 'restore-test')
        self.assertEqual(BACKUP_POINT, test['args']['snapshot'])
        app = self.app(first)
        self.assertEqual(NEWER, app['version'])
        with self.h.executor.store.connection() as db:
            spec = json.loads(db.execute('SELECT spec FROM instances WHERE id=?', (first['application'],)).fetchone()[0])
        self.assertEqual({NEWER: UPGRADE_POINT}, spec['release_points'])

    def test_a_failed_restore_test_stops_before_anything_changes(self):
        staged, first = self.live()
        self.results['restore-test'] = {'passed': False, 'seconds': 3, 'detail': 'Restored',
                                        'checks': [{'check': 'database', 'ok': False, 'detail': 'pg_restore failed'}]}
        _, made = self.updated(staged, first)
        self.pump(12)
        plan = self.plan(made['release'])
        self.assertEqual('failed', plan['state'], plan)
        self.assertIn('Nothing was changed', plan['detail'])
        self.assertNotIn('upgrade', [action for action, _ in self.calls])
        self.assertEqual(REVISION, self.app(first)['version'])

    def test_unhealthy_after_migration_is_never_rolled_back_automatically(self):
        staged, first = self.live()
        _, made = self.updated(staged, first)
        self.healthy(status=502)
        self.pump(30)
        plan = self.plan(made['release'])
        self.assertEqual('failed', plan['state'], plan)
        self.assertNotIn('revert', [item['key'] for item in plan['steps']])
        for words in ('not rolled back automatically', 'Fix forward', 'keeping the data', UPGRADE_POINT[:8]):
            self.assertIn(words, plan['detail'])
        upgrades = [command['args']['rollback'] for action, command in self.calls if action == 'upgrade']
        self.assertEqual([False], upgrades)

    def test_rollback_keeping_data_or_restoring_the_pre_update_point(self):
        staged, first = self.live()
        _, made = self.updated(staged, first)
        self.healthy()
        self.pump(12)
        self.assertEqual('active', self.plan(made['release'])['state'])
        prod_app = first['application']
        project = self.app(first)['project']
        with self.assertRaisesRegex(ControlError, f'Type ROLL BACK {project} TO {REVISION[:12]} KEEPING DATA'):
            self.h.request('release-rollback', instance=prod_app, confirmation=f'ROLL BACK {project} TO {REVISION[:12]}')
        with self.assertRaisesRegex(ControlError, f'AND RESTORE {UPGRADE_POINT[:8]}'):
            self.h.request('release-rollback', instance=prod_app, mode='restore', confirmation='yes')
        with self.assertRaisesRegex(ControlError, 'keep the data or to restore'):
            self.h.request('release-rollback', instance=prod_app, mode='drop')
        view = self.h.request('app', instance=prod_app)
        self.assertEqual(UPGRADE_POINT, view['release_state']['restore_point'])
        self.calls.clear()
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{REVISION}', 'detail': 'Rolled back'}
        self.results['restore-offsite'] = {'activation': 'staged', 'detail': 'Restored'}
        back = self.h.request('release-rollback', instance=prod_app, mode='restore',
                              confirmation=f'ROLL BACK {project} TO {REVISION[:12]} AND RESTORE {UPGRADE_POINT[:8]}')
        self.pump(12)
        plan = self.plan(back['release'])
        self.assertEqual('active', plan['state'], plan)
        self.assertEqual(['preflight', 'upgrade', 'restore', 'activate', 'verify'], [item['key'] for item in plan['steps']])
        self.assertEqual(['upgrade', 'restore-offsite', 'go-live'],
                         [action for action, _ in self.calls if action in ('upgrade', 'restore-offsite', 'go-live')])
        upgrade = next(command for action, command in self.calls if action == 'upgrade')
        self.assertTrue(upgrade['args']['rollback'])
        restore = next(command for action, command in self.calls if action == 'restore-offsite')
        self.assertEqual(UPGRADE_POINT, restore['args']['snapshot'])
        app = self.app(first)
        self.assertEqual((REVISION, 'active'), (app['version'], app['status']))

    def test_restore_rollback_needs_a_known_point_and_restore_permission(self):
        staged, first = self.live()
        _, made = self.updated(staged, first)
        self.healthy()
        self.pump(12)
        prod_app, project = first['application'], self.app(first)['project']
        with self.h.executor.store.connection(write=True) as db:
            db.execute('UPDATE backups SET status=? WHERE snapshot=?', ('failed', UPGRADE_POINT))
        with self.assertRaisesRegex(ControlError, 'not available'):
            self.h.request('release-rollback', instance=prod_app, mode='restore', confirmation='x')
        with self.h.executor.store.connection(write=True) as db:
            db.execute('UPDATE backups SET status=? WHERE snapshot=?', ('succeeded', UPGRADE_POINT))
        super().report_prod(project)  # The server's policy no longer lists restore-offsite.
        with self.assertRaisesRegex(ControlError, 'does not allow restores'):
            self.h.request('release-rollback', instance=prod_app, mode='restore', confirmation='x')

    def test_database_rotation_is_typed_audited_and_refused_during_a_release(self):
        staged, first = self.live()
        prod_app, project = first['application'], self.app(first)['project']
        with self.assertRaisesRegex(ControlError, f'Type ROTATE {project}'):
            self.h.request('app-db-rotate', instance=prod_app, confirmation='rotate')
        queued = self.h.request('app-db-rotate', instance=prod_app, confirmation=f'ROTATE {project}')
        configure = self.jobs('configure')
        self.assertEqual(queued['job'], configure[-1]['id'])
        self.assertEqual({'rotate_database': True}, json.loads(configure[-1]['args']))
        with self.assertRaises(ControlError):
            self.h.request('app-db-rotate', auth='viewer@example.test', instance=prod_app, confirmation=f'ROTATE {project}')

    def test_worker_and_database_logs_are_separate_requests(self):
        staged, first = self.live()
        project = self.app(first)['project']
        with self.h.executor.store.connection(write=True) as db:
            reported = json.loads(db.execute('SELECT policy FROM telemetry WHERE server=?', (PROD,)).fetchone()[0])
            reported[project]['services'] = ['web', 'worker', 'db']
            db.execute('UPDATE telemetry SET policy=? WHERE server=?', (json.dumps(reported), PROD))
        job = self.h.request('remote-logs', server=PROD, project=project, service='worker')
        self.assertEqual({'service': 'worker'}, json.loads(next(item for item in self.jobs('logs') if item['id'] == job)['args']))
        with self.assertRaisesRegex(ControlError, 'not part of the project'):
            self.h.request('remote-logs', server=PROD, project=project, service='caddy')
        page = pages_apps.app_page(self.h.request('app', instance=first['application']), 'csrf', True)
        for label in ('Web logs', 'Worker logs', 'Database logs'):
            self.assertIn(label, page)

    def test_pages_explain_the_data_and_both_rollback_choices(self):
        staged, first = self.live()
        _, made = self.updated(staged, first)
        self.healthy()
        self.pump(12)
        view = self.h.request('app', instance=first['application'])
        self.assertEqual('PostgreSQL 17', view['data']['database'])
        page = pages_apps.app_page(view, 'csrf', True)
        for words in ('PostgreSQL 17', f'ROTATE {view["app"]["project"]}', 'KEEPING DATA', f'AND RESTORE {UPGRADE_POINT[:8]}'):
            self.assertIn(words, page)
        self.assertNotIn('<script', page)


class StatelessStillRollsBack(ReleaseTests):
    """A release without vlyntro.json keeps Phase 7's automatic rollback (covered in test_releases); one with only
    runtime settings is still stateless."""

    def test_env_only_spec_keeps_automatic_rollback(self):
        self.use(StatefulRelease(spec={'schema': 'vlyntro.app/v1', 'env': {'API_KEY': {'label': 'API key'}}}))
        staged, first = self.live()
        self.stage_newer(staged)
        view = self.h.request('release_plan', instance=staged['instance'], target=first['application'])
        self.assertTrue(view['ready'], view['checks'])
        made = self.h.request('release-promote', instance=staged['instance'], target=first['application'],
                              confirmation=view['phrase'])
        plan = self.plan(made['release'])
        self.assertEqual(['preflight', 'upgrade', 'verify'], [item['key'] for item in plan['steps']])


for _cls in (StatefulReleaseTests, StatelessStillRollsBack):
    for _name in dir(ReleaseTests):
        if _name.startswith('test_') and _name not in _cls.__dict__:
            setattr(_cls, _name, None)

if __name__ == '__main__':
    unittest.main()
