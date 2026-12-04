"""Regression tests for the agent-side security review: each test names the finding it guards."""
import base64
import copy
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import instances
import package
import runtime
from control import ControlError
from test_package import demo_instance, reference
from testkit import harness

BCRYPT_HASH = '$2a$14$' + 'a' * 53


class DockerProcessTests(unittest.TestCase):
    def test_docker_cli_never_inherits_or_accepts_process_variables(self):
        """Finding 1 and 3: a manifest could replace PATH, and Compose could read the agent's own secrets."""
        with patch.dict(os.environ, {'CF_ACCESS_CLIENT_SECRET': 'agent-secret'}), \
                patch('runtime.subprocess.Popen', side_effect=OSError('stop')) as popen:
            with self.assertRaises(OSError):
                runtime.docker('ps', extra_env={'APP_TOKEN': 'value'})
        argv, env = popen.call_args.args[0], popen.call_args.kwargs['env']
        self.assertTrue(os.path.isabs(argv[0]))
        self.assertNotIn('CF_ACCESS_CLIENT_SECRET', env)
        self.assertEqual(env['PATH'], runtime.SAFE_PATH)
        self.assertEqual(env['APP_TOKEN'], 'value')
        for name in ('PATH', 'LD_PRELOAD', 'DOCKER_HOST', 'COMPOSE_FILE', 'HOME', 'GODEBUG', 'path'):
            with self.subTest(name), self.assertRaisesRegex(ControlError, 'cannot be passed'):
                runtime.docker('ps', extra_env={name: '/tmp'})

    def test_manifests_cannot_name_host_process_variables(self):
        for change in ('job', 'app'):
            manifest = copy.deepcopy(reference())
            if change == 'job':
                manifest['jobs']['migrate']['env'] = {'PATH': '/proc/1/root/bin:/usr/bin'}
            else:
                manifest['env']['LD_PRELOAD'] = {'value': '/tmp/x.so'}
            with self.subTest(change), self.assertRaises(ControlError):
                package.validate(manifest)

    def test_rendered_compose_keeps_every_dollar_literal(self):
        manifest = package.validate(reference())
        manifest['services']['worker']['command'] = ['sh', '-c', 'echo ${CF_ACCESS_CLIENT_SECRET} $HOME']
        text = package.render(manifest, demo_instance(), 'vlyntro-edge-demo-northwind')
        self.assertIn('$${CF_ACCESS_CLIENT_SECRET} $$HOME', text)
        self.assertNotIn(' ${', text.replace('$${', ''))


class ProxyGateTests(unittest.TestCase):
    def test_gate_user_and_hostnames_cannot_inject_proxy_configuration(self):
        """Finding 2: a newline in the gate user closed basic_auth and added directives."""
        hostile = {'user': 'demo\n\t}\n\trespond "{$CF_API_TOKEN}"', 'hash': BCRYPT_HASH}
        with self.assertRaisesRegex(ControlError, 'access gate'):
            instances.site('demo-x', {'app': 'x.demo.vlyntro.com'}, 'demo-x-web:8080', 'demo', hostile)
        with patch('instances.hash_gate') as hashed, self.assertRaisesRegex(ControlError, 'gate user'):
            instances.new_gate({'caddy': {}}, {'gate_user': 'Demo }', 'password': 'p'})
        hashed.assert_not_called()
        with self.assertRaisesRegex(ControlError, 'hostname'):
            instances.site('crm-x', {}, 'crm-x-web:8080', 'production')
        text = instances.site('demo-x', {'app': 'x.demo.vlyntro.com'}, 'demo-x-web:8080', 'demo', {'user': 'northwind', 'hash': BCRYPT_HASH})
        self.assertIn(f'\t\tnorthwind {BCRYPT_HASH}\n', text)

    def test_gate_credentials_stop_at_the_proxy_and_only_a_gated_request_carries_the_app_credential(self):
        gate = {'user': 'northwind', 'hash': BCRYPT_HASH}
        for stage in (False, True):
            text = instances.site('demo-x', {'app': 'x.demo.vlyntro.com'}, 'demo-x-web:8080', 'demo', gate, repository_stage=stage)
            # basic_auth precedes reverse_proxy in Caddy's directive order, so the mapping only runs after the gate passed.
            self.assertIn('\t@upstream_credential header X-Vlyntro-Upstream-Authorization *\n'
                          '\treverse_proxy @upstream_credential demo-x-web:8080 {\n'
                          '\t\theader_up Authorization {http.request.header.X-Vlyntro-Upstream-Authorization}\n'
                          '\t\theader_up -X-Vlyntro-Upstream-Authorization\n\t}\n', text)
            # Without the application's credential no Authorization header reaches it, not even an empty one.
            self.assertIn('\treverse_proxy demo-x-web:8080 {\n\t\theader_up -Authorization\n\t}\n', text)
        open_site = instances.site('crm-x', {'app': 'crm.example.com'}, 'crm-x-web:8080', 'production')
        self.assertNotIn('header_up', open_site)  # Without a gate the application's own Authorization passes unchanged.
        with self.assertRaisesRegex(ControlError, 'requires an access gate'):
            instances.site('demo-x', {'app': 'x.demo.vlyntro.com'}, 'demo-x-web:8080', 'demo', None, repository_stage=True)

    def test_the_gate_is_kept_on_the_server_for_resume_and_route(self):
        """Finding 4: resume and route used to drop the gate unless a login came with the command."""
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            self.assertIsNone(instances.saved_gate(directory))
            instances.save_gate(directory, {'user': 'northwind', 'hash': BCRYPT_HASH})
            self.assertEqual(instances.saved_gate(directory)['user'], 'northwind')
            self.assertEqual((directory / 'gate.json').stat().st_mode & 0o777, 0o600)
            (directory / 'gate.json').write_text(json.dumps({'user': 'x\n}', 'hash': BCRYPT_HASH}))
            with self.assertRaisesRegex(ControlError, 'stored access gate'):
                instances.saved_gate(directory)
            instances.save_gate(directory, None)
            self.assertFalse((directory / 'gate.json').exists())


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)

    def test_a_dropped_final_report_is_resent_and_replaces_the_sweep_guess(self):
        """Finding 7: once 'started' was acknowledged, a lost final result was never sent again."""
        agent = self.h.add_agent('vlyntro-core-01', {'sandbox': self.h.development_rule(['restart'])})
        agent.telemetry()
        draft = self.h.confirm('vlyntro-core-01', 'sandbox', 'restart')
        self.h.executor.run_job()
        commands = self.h.executor.fleet.deliver('vlyntro-core-01')
        real = agent.send

        def flaky(kind, body):
            if kind == 'result' and body['status'] != 'started':
                raise OSError('network dropped')
            return real(kind, body)
        with patch('runtime.execute', return_value={}), patch.object(agent, 'send', side_effect=flaky):
            agent.handle(commands)
        self.assertEqual(self.h.job(draft['id'])['status'], 'running')
        self.h.executor.fleet.sweep(at=int(time.time()) + 100000)
        self.assertEqual(self.h.job(draft['id'])['status'], 'needs review')
        agent.resend()
        job = self.h.job(draft['id'])
        self.assertEqual(job['status'], 'succeeded')
        self.assertTrue(job['detail'].startswith('Reported late'))
        with agent.state.journal() as db:
            self.assertEqual(db.execute('SELECT reported FROM commands').fetchone()[0], 1)

    def test_a_checksum_mismatch_resets_the_upload(self):
        """Finding 15: the reset was rolled back with the exception, so the key could never complete."""
        relay = self.h.executor.relay
        with self.h.executor.store.connection(write=True) as db:
            key = relay.create(db, 'vlyntro-core-01', ['northwind-vps'])
        body = {'key': key, 'index': 0, 'data': base64.b64encode(b'archive').decode(), 'final': True}
        with self.assertRaisesRegex(ControlError, 'checksum'):
            relay.put('vlyntro-core-01', {**body, 'sha256': '0' * 64})
        self.assertEqual(relay.put('vlyntro-core-01', {**body, 'sha256': hashlib.sha256(b'archive').hexdigest()}), {'stored': 0})

    def test_the_controller_worker_survives_unexpected_errors(self):
        """Finding 11: one uncaught exception stopped every later job, tick and pump."""
        calls, stop = [], threading.Event()

        def explode():
            calls.append(1)
            if len(calls) >= 3:
                stop.set()
            raise RuntimeError('unexpected')
        with patch.object(self.h.executor, 'run_job', side_effect=explode):
            worker = threading.Thread(target=self.h.executor.work, args=(stop,), kwargs={'tick_every': 3600})
            worker.start()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertGreaterEqual(len(calls), 3)

    def test_a_hung_bootstrap_without_confirmation_keeps_its_key_for_cleanup(self):
        h = self.h
        h.request('register', host='northwind-vps', label='Northwind', environment='production', address='203.0.113.7')
        started = h.request('onboard-begin', server='northwind-vps')
        line = '203.0.113.7 ' + started['public_key'].rsplit(' ', 1)[0]
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, line + '\n', '')):
            scanned = h.request('onboard-scan', server='northwind-vps')
        h.request('onboard-trust', server='northwind-vps', fingerprint=scanned['fingerprints'][0])
        draft = h.request('review', server='controller', project='northwind-vps', action='bootstrap')
        h.request('confirm', id=draft['id'], confirmation=draft['phrase'])
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('ssh', 1800)):
            h.executor.run_job()
        job = h.job(draft['id'])
        self.assertEqual(job['status'], 'failed')
        self.assertIn('did not finish', job['detail'])
        self.assertIn('may still be authorized', job['detail'])
        with h.executor.store.connection() as db:
            record = db.execute('SELECT private_key, status FROM onboarding').fetchone()
        # Review finding: nothing confirmed the server removed the key, so the controller keeps the one copy that can.
        self.assertTrue(record['private_key'])
        self.assertEqual(record['status'], 'cleanup required')
        with self.assertRaisesRegex(ControlError, 'plain email'):
            h.request('onboard-settings', acme_email='ops@vlyntro.com\n}\nimport /etc/passwd')


if __name__ == '__main__':
    unittest.main()


class ObserveOnlyTests(unittest.TestCase):
    """A staged controller on restored production state serves views and can never act."""

    def test_views_are_served_and_every_change_is_refused(self):
        h = harness(self)
        h.add_agent('vlyntro-core-01')
        h.executor.observe_only = True
        self.assertIn('vlyntro-core-01', json.dumps(h.request('fleet')))
        h.request('overview')
        for route, fields in (('register', {'host': 'new-01', 'label': 'New'}), ('enroll-code', {'server': 'vlyntro-core-01'}),
                              ('reveal', {'instance': 'x'}), ('app-deploy', {}), ('confirm', {'id': 'x'})):
            with self.subTest(route=route), self.assertRaisesRegex(ControlError, 'observe-only'):
                h.request(route, **fields)

    def test_the_cli_refuses_an_agent_socket_or_operations(self):
        import sys
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, 'executor.py', '--state', directory, '--socket', f'{directory}/s',
                                     '--observe-only', '--agent-socket', f'{directory}/a'], capture_output=True, text=True,
                                    timeout=30)
        self.assertEqual(2, result.returncode)
        self.assertIn('views only', result.stderr)
