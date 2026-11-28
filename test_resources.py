import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fixtures
import resources
import runtime
from control import ControlError
from resources import GiB, MiB
from testkit import VIEW, harness

NOW = int(time.time())
SPEC = {'app': {'cpus': 0.75, 'cpu_shares': 512, 'mem_limit': 768 * MiB, 'mem_reservation': 256 * MiB, 'pids_limit': 256}}


class SpecTests(unittest.TestCase):
    def test_parse_and_validate(self):
        self.assertEqual([resources.parse_memory(v) for v in ('512m', '1.5g', '64 MiB', 1024, '', None)],
                         [512 * MiB, int(1.5 * GiB), 64 * MiB, 1024, None, None])
        with self.assertRaisesRegex(ControlError, 'memory value'):
            resources.parse_memory('lots')
        cases = [
            ({'app': {'cpus': 9}}, 'between 0.05 and 4'),
            ({'app': {'mem_limit': 100 * MiB, 'mem_reservation': 200 * MiB}}, 'reservation cannot exceed'),
            ({'app': {'cpu_shares': 1}}, 'CPU weight'),
            ({'app': {'pids_limit': 4}}, 'process limit'),
            ({'app': {'mem_limit': True}}, 'must be a number'),
            ({'worker': {'cpus': 1}}, 'managed services'),
            ({'app': {'privileged': True}}, 'Invalid resource'),
        ]
        for spec, message in cases:
            with self.subTest(message), self.assertRaisesRegex(ControlError, message):
                resources.validate(spec, ['app'], 4, 16 * GiB)
        self.assertEqual(resources.validate({'app': {'cpus': 0.333}}, ['app'], 4, 16 * GiB)['app']['cpus'], 0.33)
        fields = {'app.cpus': '0.5', 'app.mem_limit': '512m', 'app.mem_reservation': '', 'app.pids_limit': '128'}
        self.assertEqual(resources.from_form(['app'], fields)['app'],
                         {'cpus': 0.5, 'cpu_shares': None, 'mem_limit': 512 * MiB, 'mem_reservation': None, 'pids_limit': 128})

    def test_render_sets_both_compose_forms_deterministically(self):
        text = resources.render(SPEC)
        self.assertEqual(text, resources.render(json.loads(json.dumps(SPEC))))
        for line in ('    mem_limit: "768m"', '    cpus: 0.75', '    cpu_shares: 512', '          memory: "768m"',
                     '          cpus: "0.75"', '          pids: 256', '    mem_reservation: "256m"'):
            self.assertIn(line + '\n', text)
        self.assertIn('services: {}', resources.render({'app': dict.fromkeys(resources.FIELDS)}))
        self.assertIn('-    mem_limit: "768m"', resources.diff(text, resources.render({'app': {**SPEC['app'], 'mem_limit': 1024 * MiB}})))

    def test_capacity_blocks_warnings_and_budgets(self):
        snapshot = fixtures.snapshot('vlyntro-core-01', NOW)
        assigned = {'client-northwind': 'Client deployments', 'demo-harbor': 'Client deployments'}
        plan = [('Client deployments', GiB)]
        ok = resources.analyze(snapshot, {}, plan, assigned)
        self.assertEqual(ok['blocks'], [])
        self.assertEqual(ok['usable'], 16 * GiB - int(16 * GiB * 0.06))
        greedy = {'client-northwind': {'app': {**dict.fromkeys(resources.FIELDS), 'mem_limit': int(15.5 * GiB),
                                               'mem_reservation': int(15.5 * GiB)}}}
        result = resources.analyze(snapshot, greedy, plan, assigned)
        self.assertTrue(any('reservations would total' in item for item in result['blocks']))
        self.assertTrue(any('over its provisional' in item for item in result['warnings']))
        tiny = {'client-northwind': {'app': {**dict.fromkeys(resources.FIELDS), 'mem_limit': 32 * MiB}}}
        self.assertTrue(any('would be killed' in item for item in resources.analyze(snapshot, tiny, plan, assigned)['blocks']))
        self.assertFalse(any('no memory limit' in item for item in ok['warnings']))
        legacy = resources.analyze(fixtures.snapshot('vlyntro-dev', NOW), {}, plan, {})
        self.assertTrue(any('6 running containers have no memory limit' in item for item in legacy['warnings']))

    def test_recommendations_need_a_day_of_data(self):
        thin = {'p50': 100 * MiB, 'p95': 150 * MiB, 'p99': 180 * MiB, 'max': 200 * MiB, 'samples': 50, 'span_seconds': 3600}
        self.assertIsNone(resources.recommend(thin, None, None, 4))
        rich = {**thin, 'samples': 2000, 'span_seconds': 7 * 86400}
        cpu = {'p50': 10, 'p95': 40, 'p99': 60, 'max': 90, 'samples': 2000, 'span_seconds': 7 * 86400}
        advice = resources.recommend(rich, cpu, {'max': 30, 'samples': 2000, 'p50': 10, 'p95': 20, 'p99': 25, 'span_seconds': 1}, 4)
        self.assertEqual(advice['mem_limit'], 256 * MiB)  # max(180*1.3, 200*1.15) = 234 MiB -> 256 MiB
        self.assertEqual(advice['mem_reservation'], 112 * MiB)
        self.assertEqual(advice['cpus'], 0.8)
        self.assertEqual(advice['pids_limit'], 64)

    def test_fingerprint_ignores_managed_keys_but_not_privilege(self):
        base = {'services': {'app': {'image': 'ghcr.io/x/app@sha256:' + 'a' * 64, 'mem_limit': '1', 'cpus': 1,
                                     'deploy': {'resources': {'limits': {'memory': '1'}}}}}}
        policy = {'release_services': ['app']}
        digest = runtime.managed_fingerprint(json.dumps(base).encode(), policy)
        changed = json.loads(json.dumps(base))
        changed['services']['app'].update(mem_limit='2', cpus=2, image='ghcr.io/x/app@sha256:' + 'b' * 64)
        changed['services']['app']['deploy']['resources']['limits']['memory'] = '2'
        self.assertEqual(runtime.managed_fingerprint(json.dumps(changed).encode(), policy), digest)
        changed['services']['app']['privileged'] = True
        self.assertNotEqual(runtime.managed_fingerprint(json.dumps(changed).encode(), policy), digest)
        self.assertNotEqual(runtime.managed_fingerprint(json.dumps(base).encode(), {}), digest)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name, 'compose.resources.yaml')
        self.file.write_text('services: {}\n')
        self.rule = {'services': ['app'], 'resources_file': str(self.file), 'compose_fingerprint': 'a' * 64,
                     'environment': 'production'}
        self.command = {'project': 'crm', 'job': 'j' * 32,
                        'args': {'spec': SPEC, 'expected_sha256': resources.file_digest(self.file)}}

    def resolved(self, *args, **kwargs):
        text = self.file.read_text()
        app = {'image': 'x'}
        if 'mem_limit' in text:
            app.update(cpus=0.75, cpu_shares=512, mem_limit=str(768 * MiB), mem_reservation=str(256 * MiB), pids_limit=256)
        return json.dumps({'services': {'app': app}}).encode()

    def patches(self, mutate):
        return [patch('resources.host_capacity', return_value=(4, 16 * GiB)),
                patch('runtime.compose_profile', return_value=(['/srv/crm/compose.yaml', str(self.file)], {})),
                patch('runtime.configuration', side_effect=self.resolved),
                patch('runtime.fingerprint_matches', return_value=True),
                patch('runtime.mutate', side_effect=mutate),
                patch('runtime.container_id', return_value='c' * 64),
                patch('resources.settle')]

    def run_apply(self, mutate):
        managers = self.patches(mutate)
        for manager in managers:
            manager.start()
            self.addCleanup(manager.stop)
        return resources.apply_action(None, self.command, self.rule)

    def test_apply_writes_override_and_recreates(self):
        calls = []
        result = self.run_apply(lambda *args, **kwargs: calls.append(args))
        self.assertIn('mem_limit: "768m"', self.file.read_text())
        self.assertEqual(result['override_sha256'], resources.file_digest(self.file))
        self.assertEqual(calls[0][-2:], ('--', 'app'))
        self.assertIn('--no-build', calls[0])

    def test_failed_apply_restores_previous_limits(self):
        calls = []

        def mutate(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise runtime.OutcomeUnknown('health check failed')
        with self.assertRaisesRegex(ControlError, 'rolled back'):
            self.run_apply(mutate)
        self.assertEqual(self.file.read_text(), 'services: {}\n')
        self.assertEqual(len(calls), 2)

    def test_late_oom_during_settle_rolls_back(self):
        calls = []
        states = iter([({'Status': 'running'}, 0), ({'Status': 'running'}, 0), ({'Status': 'exited', 'OOMKilled': True}, 0)])
        managers = self.patches(lambda *args, **kwargs: calls.append(args))
        managers[-1] = patch('resources.container_state', side_effect=lambda container: next(states))
        for manager in managers:
            manager.start()
            self.addCleanup(manager.stop)
        with patch('time.sleep'), self.assertRaisesRegex(ControlError, 'rolled back.*memory limit'):
            resources.apply_action(None, self.command, self.rule)
        self.assertEqual(self.file.read_text(), 'services: {}\n')
        self.assertEqual(len(calls), 2)

    def test_stale_preview_is_refused(self):
        self.command['args']['expected_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ControlError, 'changed since the preview'):
            self.run_apply(lambda *args, **kwargs: None)
        self.assertEqual(self.file.read_text(), 'services: {}\n')


class ControllerTests(unittest.TestCase):
    def test_preview_confirm_apply_history(self):
        h = harness(self)
        rule = h.development_rule(['resources'], services=['app'], resources_file='/srv/x/compose.resources.yaml',
                                  files=['/srv/x/compose.yaml', '/srv/x/compose.resources.yaml'], budget='Client deployments')
        snapshot = fixtures.snapshot('vlyntro-core-01', NOW)
        for row in snapshot['containers']:
            if row['project'] == 'demo-harbor':
                row['project'] = 'sandbox'
        agent = h.add_agent('vlyntro-core-01', {'sandbox': rule}, collector=lambda: snapshot)
        agent.telemetry()
        fields = {'app.cpus': '0.5', 'app.mem_limit': '384m', 'app.mem_reservation': '128m', 'app.pids_limit': '128'}
        draft = h.request('review', server='vlyntro-core-01', project='sandbox', action='resources', args={'fields': fields})
        preview = draft['preview']
        self.assertIn('+    mem_limit: "384m"', preview['diff'])
        self.assertEqual(preview['recreates'], ['app'])
        self.assertTrue(any(row['name'] == 'Client deployments' for row in preview['analysis']['budgets']))
        with self.assertRaisesRegex(ControlError, 'killed'):
            h.request('review', server='vlyntro-core-01', project='sandbox', action='resources',
                      args={'fields': {**fields, 'app.mem_limit': '16m', 'app.mem_reservation': ''}})
        h.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        h.executor.run_job()
        with patch('resources.apply_action', return_value={'override_sha256': 'b' * 64, 'detail': 'Limits applied'}) as apply:
            agent.actions['resources'] = apply
            agent.poll()
        command = apply.call_args.args[1]
        self.assertEqual(command['args']['spec']['app']['mem_limit'], 384 * MiB)
        self.assertEqual(h.job(draft['id'])['status'], 'succeeded')
        editor = h.request('resource-editor', VIEW, server='vlyntro-core-01', project='sandbox')
        self.assertEqual(editor['changes'][0]['status'], 'applied')
        self.assertEqual(editor['services'][0]['current']['mem_limit'], 256 * MiB)
        overview = h.request('resources', VIEW)
        self.assertEqual(overview['changes'][0]['project'], 'sandbox')
        self.assertNotIn('actor', overview['changes'][0])
        h.request('budget', name='Client deployments', memory='3.5g')
        self.assertEqual(h.request('resources', VIEW)['budgets'][2]['memory'], int(3.5 * GiB))
        with self.assertRaisesRegex(ControlError, 'Operator'):
            h.request('budget', VIEW, name='Client deployments', memory='9g')


if __name__ == '__main__':
    unittest.main()
