import contextlib
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest

import pages_infra
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import agent as agent_module
import collect_host
import executor
import fixtures
import gateway
import isolation
import protocol
import schema
from control import ControlError
from metrics import Metrics
from testkit import OP, VIEW, harness

NOW = int(time.time())


class SchemaTests(unittest.TestCase):
    def test_phase2_database_upgrades_in_place_with_chained_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, 'control.db')
            with contextlib.closing(sqlite3.connect(path)) as db, db:
                db.executescript(schema.PHASE_2)
                db.execute("INSERT INTO servers VALUES ('staging', 'Staging', 'isolated', 1)")
                db.execute("INSERT INTO jobs VALUES ('j1', 'op', 'sandbox', 'stop', 'needs review', 1, 1, '')")
                for event in ('queued', 'running', 'needs review'):
                    db.execute("INSERT INTO journal (id, at, actor, project, action, event, detail) "
                               "VALUES ('j1', 1, 'op', 'sandbox', 'stop', ?, '')", (event,))
            store = executor.Store(path)
            self.assertEqual(store.verify_journal(), (3, None))
            with store.connection() as db:
                self.assertEqual(dict(db.execute('SELECT host, status, environment FROM servers').fetchone()),
                                 {'host': 'staging', 'status': 'pending', 'environment': 'isolated'})
                self.assertEqual(db.execute('SELECT server FROM jobs').fetchone()[0], 'local')
                self.assertEqual(db.execute('SELECT count(*) FROM budgets').fetchone()[0], 6)
            # Migration is idempotent and the existing job still blocks a duplicate active job.
            executor.Store(path)
            with self.assertRaises(sqlite3.IntegrityError), store.connection(write=True) as db:
                db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail) "
                           "VALUES ('j2', 'op', 'sandbox', 'start', 'queued', 2, 2, '')")

    def test_journal_tamper_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            store = executor.Store(Path(directory, 'control.db'))
            for index in range(4):
                with store.connection(write=True) as db:
                    store.record(db, {'id': str(index), 'actor': OP, 'project': 'p', 'action': 'a'}, 'event')
            self.assertEqual(store.verify_journal(), (4, None))
            with store.connection(write=True) as db:
                db.execute("UPDATE journal SET actor='attacker' WHERE seq=3")
            self.assertEqual(store.verify_journal(), (2, 3))


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)

    def test_enrollment_telemetry_presence_and_metrics(self):
        agent = self.h.add_agent('vlyntro-core-01')
        agent.telemetry()
        fleet = self.h.request('fleet', VIEW)
        server = fleet['servers'][0]
        self.assertEqual((server['host'], server['presence'], server['status']), ('vlyntro-core-01', 'online', 'enrolled'))
        self.assertEqual(server['summary']['cpu_count'], 4)
        self.assertNotIn('sign_key', server)
        self.assertNotIn('verifier', server)
        self.assertEqual(server['key_fingerprint'], protocol.fingerprint(agent.identity.sign_public))
        detail = self.h.request('server', VIEW, server='vlyntro-core-01', range='1h')
        self.assertTrue(detail['series']['cpu'])
        self.assertIn('client-northwind', detail['isolation'])
        self.assertNotIn('services', detail['snapshot'])

    def test_controller_tick_rolls_up_metrics_for_long_ranges(self):
        self.h.add_agent('vlyntro-core-01').telemetry()
        metrics = self.h.executor.fleet.metrics
        start = (NOW - 3 * 86400) // 60 * 60
        for minute in range(0, 3 * 1440, 15):
            metrics.record('vlyntro-core-01', start + minute * 60, [('host', 'cpu', 20)])
        self.assertEqual(self.h.request('usage', VIEW, range='7d')['series']['cpu'], [])
        self.h.executor.tick()
        self.assertTrue(self.h.request('usage', VIEW, range='7d')['series']['cpu'])
        with metrics.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM samples WHERE at < ?', (NOW - 49 * 3600,)).fetchone()[0], 0)
            rolled = db.execute('SELECT count(*) FROM rollups').fetchone()[0]
        metrics.record('vlyntro-core-01', NOW - 4 * 86400, [('host', 'cpu', 20)])
        self.h.executor.tick()  # Within five minutes of the last rollup: nothing new is summarised.
        with metrics.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM rollups').fetchone()[0], rolled)

    def test_enrollment_code_is_single_use_and_controller_key_is_pinned(self):
        self.h.request('register', host='arcsales-01', label='ArcSales', environment='production')
        code = self.h.request('enroll-code', server='arcsales-01')
        state = agent_module.State(self.h.root / 'mismatch')
        policy = self.h.write_policy('arcsales-01', {})
        impostor = agent_module.Agent(state, policy, agent_module.UnixTransport(str(self.h.socket)), check_owner=False)
        with self.assertRaisesRegex(ControlError, 'fingerprint'):
            impostor.enroll('arcsales-01', code['code'], '0000-0000-0000-0000-0000-0000-0000-0000')
        second = agent_module.Agent(agent_module.State(self.h.root / 'second'), policy,
                                    agent_module.UnixTransport(str(self.h.socket)), check_owner=False)
        with self.assertRaisesRegex(ControlError, 'Rejected'):
            second.enroll('arcsales-01', code['code'], code['controller_fingerprint'])
        with self.assertRaisesRegex(ControlError, 'unenrolled'):
            self.h.request('enroll-code', server='arcsales-01')
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('enroll-code', VIEW, server='arcsales-01')

    def test_replay_and_revocation(self):
        agent = self.h.add_agent('vlyntro-dev')
        envelope = protocol.seal(agent.identity, 'vlyntro-dev', agent.state.next_seq(), 'poll', {})
        self.assertEqual(self.h.executor.agent_request({'type': 'agent', 'envelope': envelope}), {'commands': []})
        with self.assertRaises(protocol.ProtocolError):
            self.h.executor.agent_request({'type': 'agent', 'envelope': envelope})
        draft = self.h.request('review', server='controller', project='vlyntro-dev', action='revoke')
        self.assertEqual(draft['phrase'], 'REVOKE vlyntro-dev@controller')
        self.h.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        self.h.executor.run_job()
        with self.assertRaisesRegex(ControlError, 'Rejected'):
            agent.poll()
        self.assertEqual(self.h.request('fleet')['servers'][0]['presence'], 'revoked')
        # An application still recorded on the server blocks removal until it is deleted.
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO instances (id, customer, server, project, kind, template, version, status, created, updated) "
                       "VALUES ('i1', '', 'vlyntro-dev', 'dev-left', 'development', 't', '1', 'archived', 0, 0)")
        revoked = {'host': 'vlyntro-dev', 'status': 'revoked'}
        page = pages_infra.server_removal(revoked, [{'project': 'dev-left', 'status': 'archived'}], 'csrf', '/servers/vlyntro-dev/settings')
        self.assertIn('Delete these applications first', page)
        self.assertNotIn('remove-server', page)
        self.assertIn('value="remove-server"', pages_infra.server_removal(revoked, [], 'csrf', '/'))
        self.assertIn('value="revoke"', pages_infra.server_removal({**revoked, 'status': 'enrolled'}, [], 'csrf', '/'))
        with self.assertRaisesRegex(ControlError, 'Delete or move its applications first: dev-left'):
            self.h.request('review', server='controller', project='vlyntro-dev', action='remove-server')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE instances SET status='deleted' WHERE id='i1'")
        draft = self.h.request('review', server='controller', project='vlyntro-dev', action='remove-server')
        self.assertEqual('REMOVE-SERVER vlyntro-dev@controller', draft['phrase'])
        self.h.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        self.h.executor.run_job()
        self.assertEqual(self.h.request('fleet')['servers'], [])
        self.assertEqual(self.h.executor.store.verify_journal()[1], None)

    def test_remote_job_round_trip_is_audited(self):
        agent = self.h.add_agent('vlyntro-core-01', {'sandbox': self.h.development_rule(['restart'])})
        agent.telemetry()
        draft = self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.assertEqual(draft['phrase'], 'RESTART sandbox@vlyntro-core-01')
        self.assertTrue(self.h.executor.run_job())
        self.assertEqual(self.h.job(draft['id'])['status'], 'dispatched')
        with patch('runtime.execute', return_value={}) as run:
            agent.poll()
        self.assertEqual(run.call_args.kwargs['environments'], ('development', 'staging', 'production'))
        self.assertEqual(self.h.job(draft['id'])['status'], 'succeeded')
        events = [row['event'] for row in self.h.executor.store.overview()['audit'] if row['id'] == draft['id']]
        self.assertEqual(events, ['succeeded', 'running', 'dispatched', 'running', 'queued'])
        with self.assertRaisesRegex(ControlError, 'unavailable'):
            self.h.request('review', server='vlyntro-core-01', project='sandbox', action='stop')

    def test_agent_refuses_signed_commands_outside_local_policy(self):
        """A fully compromised controller can sign anything; the agent's policy still decides."""
        agent = self.h.add_agent('vlyntro-core-01', {'sandbox': self.h.development_rule(['restart'])})
        identity = self.h.executor.fleet.identity
        commands = [
            protocol.sign_command(identity, 'vlyntro-core-01', 'a' * 32, 'stop', 'sandbox', {}),
            protocol.sign_command(identity, 'vlyntro-core-01', 'b' * 32, 'restart', 'vlyntro-crm', {}),
            protocol.sign_command(identity, 'vlyntro-core-01', 'c' * 32, 'shell', 'sandbox', {'cmd': 'id'}),
            protocol.sign_command(protocol.Identity(), 'vlyntro-core-01', 'd' * 32, 'restart', 'sandbox', {}),
            protocol.sign_command(identity, 'arcsales-01', 'e' * 32, 'restart', 'sandbox', {}),
        ]
        reports = []
        with patch('runtime.execute') as run, patch.object(agent, 'report', side_effect=lambda *a, **k: reports.append(a)):
            agent.handle(commands)
        run.assert_not_called()
        self.assertEqual([status for _, status, *rest in reports if status != 'started'], ['failed'] * 3)
        with agent.state.journal() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM commands').fetchone()[0], 3)

    def test_redelivered_command_runs_once_and_interrupted_is_held(self):
        agent = self.h.add_agent('vlyntro-core-01', {'sandbox': self.h.development_rule(['restart'])})
        agent.telemetry()
        draft = self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.h.executor.run_job()
        commands = self.h.executor.fleet.deliver('vlyntro-core-01')
        with patch('runtime.execute', return_value={}) as run:
            agent.handle(commands)
            agent.handle(commands)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.h.job(draft['id'])['status'], 'succeeded')
        # Simulate a crash after the journal entry but before completion.
        command = protocol.sign_command(self.h.executor.fleet.identity, 'vlyntro-core-01', 'f' * 32, 'restart', 'sandbox', {})
        with agent.state.journal() as db:
            db.execute("INSERT INTO commands (id, job, action, project, status, started) VALUES (?,?,?,?,'started',0)",
                       (command['id'], 'f' * 32, 'restart', 'sandbox'))
        reports = []
        with patch('runtime.execute') as run, patch.object(agent, 'report', side_effect=lambda *a, **k: reports.append(a)):
            agent.handle([command])
        run.assert_not_called()
        self.assertEqual(reports[-1][1], 'needs review')

    def test_undelivered_commands_expire_and_silent_agents_need_review(self):
        agent = self.h.add_agent('vlyntro-core-01', {'sandbox': self.h.development_rule(['restart'])})
        agent.telemetry()
        draft = self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.h.executor.run_job()
        self.h.executor.fleet.sweep(at=int(time.time()) + 601)
        self.assertEqual(self.h.job(draft['id'])['status'], 'failed')
        second = self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.h.executor.run_job()
        self.h.executor.fleet.deliver('vlyntro-core-01')
        self.h.executor.fleet.sweep(at=int(time.time()) + 601)
        self.assertEqual(self.h.job(second['id'])['status'], 'needs review')
        with self.assertRaisesRegex(ControlError, 'active or awaiting review'):
            self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.h.request('acknowledge', id=second['id'])
        self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')


class PolicyTests(unittest.TestCase):
    def write(self, directory, policy, mode=0o644):
        path = Path(directory, 'policy.json')
        path.write_text(json.dumps(policy))
        path.chmod(mode)
        return path

    def test_policy_rejects_writable_files_and_unsafe_rules(self):
        rule = {'environment': 'production', 'service': 'app', 'files': ['/srv/a/compose.yaml'],
                'compose_fingerprint': 'a' * 64, 'actions': ['restart']}
        with tempfile.TemporaryDirectory() as directory:
            load = lambda path: agent_module.load_policy(path, check_owner=False)  # Ownership is tested below.
            self.assertEqual(load(self.write(directory, {'server': 'core', 'projects': {'a': rule}}))['projects']['a']['services'], ['app'])
            with self.assertRaisesRegex(ValueError, 'writable'):
                load(self.write(directory, {'server': 'core'}, 0o666))
            cases = [
                ({'a': {**rule, 'actions': ['shell']}}, 'unknown action'),
                ({'a': {**rule, 'compose_fingerprint': ''}}, 'fingerprint'),
                ({'vlyntro-deploy': {**rule, 'actions': ['stop']}}, 'own stacks'),
                ({'a': {**rule, 'actions': ['resources']}}, 'resources_file'),
                ({'a': {**rule, 'hot_volumes': ['x']}}, 'hot_volumes'),
                ({'a': {**rule, 'registries': ['https://evil/']}}, 'registries'),
                ({'a': {**rule, 'environment': 'root'}}, 'environment'),
            ]
            for projects, message in cases:
                with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                    load(self.write(directory, {'server': 'core', 'projects': projects}))
            with patch('os.geteuid', return_value=1000), patch('os.stat') as info:
                info.return_value = SimpleNamespace(st_mode=0o100644, st_uid=1000)
                with self.assertRaisesRegex(ValueError, 'owned by root'):
                    agent_module.load_policy(self.write(directory, {'server': 'core'}))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        keys = SimpleNamespace(get_signing_key_from_jwt=lambda value: SimpleNamespace(key=self.key.public_key()))
        handler = type('Handler', (gateway.Handler,), {
            'tokens': gateway.ServiceTokens('test-team', 'a' * 64, 'agentclient.access', keys),
            'socket_path': str(self.h.socket)})
        self.server = gateway.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join()))
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def assertion(self, **claims):
        issued_at = int(time.time())
        base = {'aud': ['a' * 64], 'iss': 'https://test-team.cloudflareaccess.com',
                'exp': issued_at + 60, 'iat': issued_at,
                'common_name': 'agentclient.access', 'type': 'app'}
        return jwt.encode({**base, **claims}, self.key, algorithm='RS256', headers={'kid': 'k'})

    def post(self, path, body, assertion=None, content_type='application/json'):
        headers = {'Content-Type': content_type}
        if assertion:
            headers['Cf-Access-Jwt-Assertion'] = assertion
        request = urllib.request.Request(self.url + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_service_token_and_limits(self):
        agent = self.h.add_agent('vlyntro-core-01')
        envelope = protocol.seal(agent.identity, 'vlyntro-core-01', agent.state.next_seq(), 'poll', {})
        body = json.dumps(envelope).encode()
        self.assertEqual(self.post('/v1/agent', body)[0], 403)
        self.assertEqual(self.post('/v1/agent', body, self.assertion(common_name='other.access'))[0], 403)
        self.assertEqual(self.post('/v1/agent', body, self.assertion(aud=['b' * 64]))[0], 403)
        self.assertEqual(self.post('/v1/agent', body, self.assertion(), 'text/plain')[0], 400)
        self.assertEqual(self.post('/v1/agent', body, self.assertion()), (200, {'result': {'commands': []}}))
        self.assertEqual(self.post('/v1/agent', body, self.assertion()), (403, {'error': 'Rejected'}))
        self.assertEqual(self.post('/v1/enroll', b'x' * (64 * 1024 + 1), self.assertion())[0], 400)
        self.assertEqual(self.post('/v1/unknown', body, self.assertion())[0], 404)

    def test_crm_events_are_verified_over_the_exact_bytes(self):
        import hashlib
        import hmac
        self.h.executor.crm_secret = 's' * 64
        customer = self.h.request('customer-create', company='Northwind', crm_ref='crm-9')
        raw = b'{"id": "evt_gateway01", "type": "proposal.accepted",   "customer": {"ref": "crm-9"}}'
        stamp = str(NOW)
        signature = hmac.new(b's' * 64, stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
        request = urllib.request.Request(self.url + '/v1/crm-events', data=raw, headers={
            'Content-Type': 'application/json', 'Cf-Access-Jwt-Assertion': self.assertion(),
            'Vlyntro-Signature': f't={stamp},v1={signature}'})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(json.loads(response.read()), {'result': {'status': 'applied'}})
        self.assertEqual(self.h.request('customer', customer=customer)['customer']['stage'], 'won')
        tampered = urllib.request.Request(self.url + '/v1/crm-events', data=raw.replace(b'   ', b' '), headers={
            'Content-Type': 'application/json', 'Cf-Access-Jwt-Assertion': self.assertion(),
            'Vlyntro-Signature': f't={stamp},v1={signature}'})
        with self.assertRaises(urllib.error.HTTPError) as failure:
            urllib.request.urlopen(tampered)
        self.assertEqual(failure.exception.code, 403)  # A signature mismatch is a rejection, not a conflict.
        failure.exception.close()


class MetricsTests(unittest.TestCase):
    def test_rollup_query_distribution_and_forecast(self):
        with tempfile.TemporaryDirectory() as directory:
            metrics = Metrics(Path(directory, 'metrics.db'))
            start = (NOW - 40 * 3600) // 60 * 60
            for minute in range(0, 40 * 60, 5):
                metrics.record('core', start + minute * 60, [('host', 'cpu', 10 + minute % 50), ('host', 'nan', float('nan'))])
            metrics.rollup(now=NOW)
            raw = metrics.query('core', 'host', 'cpu', 86400, 24, now=NOW)
            self.assertLessEqual(len(raw), 25)
            self.assertTrue(all(peak >= avg for _, avg, peak in raw))
            self.assertEqual(metrics.query('core', 'host', 'nan', 3600), [])
            spread = metrics.distribution('core', 'host', 'cpu', 86400, now=NOW)
            self.assertLessEqual(spread['p50'], spread['p95'])
            self.assertEqual(spread['max'], 55)
            with metrics.connection() as db:
                self.assertGreater(db.execute('SELECT count(*) FROM rollups WHERE tier=900').fetchone()[0], 100)
            disk = Metrics(Path(directory, 'disk.db'))
            for day in range(20):
                disk.record('core', NOW - (20 - day) * 86400, [('host', 'disk', 100 + day * 5)])
            disk.rollup(now=NOW)
            forecast = disk.forecast('core', 'host', 'disk', 300, days=30, now=NOW)
            self.assertAlmostEqual(forecast['slope_per_day'], 5, delta=0.5)
            self.assertAlmostEqual(forecast['days'], (300 - 195) / 5, delta=3)


    def test_coverage_counts_reporting_slots_per_day_from_raw_samples_and_rollups(self):
        with tempfile.TemporaryDirectory() as directory:
            metrics = Metrics(Path(directory, 'metrics.db'))
            today = NOW // 86400 * 86400
            slots = list(range(today - 3 * 86400 + 43200, today - 2 * 86400, 900))   # from midday, three days ago
            slots += list(range(today - 2 * 86400, today - 86400, 900))               # all of the day before yesterday
            slots += list(range(today - 86400, today - 43200, 900))                   # yesterday morning only
            slots += list(range(today, NOW // 900 * 900 + 1, 900))                    # today so far
            for at in slots:
                metrics.record('core', at, [('host', 'cpu', 5)])
            expected = [None] * 26 + [1.0, 1.0, 0.5, 1.0]
            self.assertEqual(expected, [fraction for _, fraction in metrics.coverage('core', 'host', 'cpu', 30, now=NOW)])
            metrics.rollup(now=NOW)  # Older raw samples are pruned; the 15-minute rollups still count.
            self.assertEqual(expected, [fraction for _, fraction in metrics.coverage('core', 'host', 'cpu', 30, now=NOW)])
            self.assertEqual([None] * 30, [fraction for _, fraction in metrics.coverage('core', 'host', 'missing', 30, now=NOW)])


class CollectorAndIsolationTests(unittest.TestCase):
    def test_inspect_projection_drops_environment_and_sources(self):
        raw = {'Name': '/app', 'Image': 'sha256:x', 'Created': '2026-11-01T00:00:00Z',
               'Config': {'Image': 'postgres:17', 'Env': ['POSTGRES_PASSWORD=secret-value'], 'Cmd': ['--token=secret-value'],
                          'Labels': {'com.docker.compose.project': 'crm', 'com.docker.compose.service': 'backup',
                                     'secret.label': 'secret-value'}, 'User': '999'},
               'State': {'Status': 'running', 'OOMKilled': True, 'ExitCode': 0},
               'HostConfig': {'Memory': 1024, 'NanoCpus': 500000000, 'Binds': ['/root/secret-value:/x'], 'PidsLimit': 0},
               'Mounts': [{'Type': 'bind', 'Source': '/root/secret-value', 'Destination': '/x', 'RW': True}],
               'RestartCount': 4}
        with patch('collect_host.command', side_effect=['a' * 64, json.dumps([raw])]):
            row = collect_host.container_inventory()[0]
        self.assertNotIn('secret-value', json.dumps(row))
        self.assertEqual((row['database'], row['cpu_limit'], row['pids_limit'], row['restart_count'], row['oom_killed']),
                         ('', 0.5, None, 4, True))
        self.assertEqual(row['health'], 'not configured')
        self.assertEqual(collect_host.quantity('1.5GiB'), int(1.5 * 1024 ** 3))
        self.assertEqual(collect_host.quantity('12kB'), 12000)
        self.assertIsNone(collect_host.quantity('12 parsecs'))

    def test_isolation_findings(self):
        snapshot = fixtures.snapshot('vlyntro-core-01', NOW)
        rows = snapshot['containers']
        rows[6]['ports'] = {'5432/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '5432'}]}
        rows[5]['mounts'].append({'type': 'bind', 'name': '', 'destination': '/var/run/docker.sock', 'writable': False,
                                  'docker_socket': True})
        rows[7]['isolation']['cap_add'] = ['CAP_SYS_ADMIN']
        rows[7]['networks'].append('client-northwind_default')
        findings = isolation.audit(rows)
        checks = {item['check'] for item in findings['client-northwind']}
        self.assertTrue({'public-database', 'docker-socket'} <= checks)
        self.assertEqual(isolation.grade(findings['client-northwind']), 'exposed')
        demo = {item['check'] for item in findings['demo-harbor']}
        self.assertTrue({'capabilities', 'shared-network'} <= demo)
        self.assertNotIn('shared-network', {item['check'] for item in findings['caddy']})
        self.assertNotIn('public-port', {item['check'] for item in findings['caddy']})


if __name__ == '__main__':
    unittest.main()
