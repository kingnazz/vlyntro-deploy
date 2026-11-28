import datetime
import json
import os
import re
import socketserver
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import app
import executor
import runtime
from access import Access
from control import ControlError, call

OP = 'operator@example.test'
VIEW = 'viewer@example.test'
SECOND_OP = 'second@example.test'
AUD = 'a' * 64


class AccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        keys = SimpleNamespace(get_signing_key_from_jwt=lambda value: SimpleNamespace(key=cls.key.public_key()))
        cls.access = Access('test-team', AUD, VIEW, OP, keys)
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        cls.claims = dict(email=OP, aud=[AUD], iss=cls.access.issuer, exp=now+60, iat=now, sub='operator', type='app')

    def token(self, **claims):
        return jwt.encode({**self.claims, **claims}, self.key, algorithm='RS256', headers={'kid': 'test-key'})

    def test_email_and_role_from_signed_claims(self):
        self.assertEqual(self.access.identity(self.token(email=OP.upper())), OP)
        self.assertEqual(self.access.identity(self.token(email=VIEW)), VIEW)
        self.assertNotIn(VIEW, self.access.operators)

    def test_rejects_wrong_audience_issuer_expired_and_service_assertions(self):
        for claim in [{'email': 'unlisted@example.test'}, {'aud': ['b' * 64]}, {'iss': 'https://other.example.test'},
                      {'exp': 1}, {'type': 'service'}, {'email': None}]:
            with self.subTest(claim=claim):
                self.assertIsNone(self.access.identity(self.token(**claim)))

    def test_rejects_unsigned_or_wrong_key(self):
        forged = jwt.encode(self.claims, 'd' * 32, algorithm='HS256', headers={'kid': 'test-key'})
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wrong_key = jwt.encode(self.claims, other, algorithm='RS256', headers={'kid': 'test-key'})
        self.assertIsNone(self.access.identity(forged))
        self.assertIsNone(self.access.identity(wrong_key))

    def test_app_refuses_basic_authorization_and_requires_same_origin_csrf(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'DB_PATH': directory+'/app.db',
                                                                               'DEMO_MODE': '0', 'CSRF_SECRET': 'g' * 32}):
            class Handler(app.Handler):
                access = self.access
                control_socket = '/unavailable-by-design'

            with app.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                url = f'http://127.0.0.1:{server.server_port}'
                try:
                    with self.assertRaises(urllib.error.HTTPError) as failure:
                        urllib.request.urlopen(urllib.request.Request(url, headers={'Authorization': 'Basic fixture'}))
                    self.assertEqual(failure.exception.code, 401)
                    failure.exception.close()
                    handler = object.__new__(Handler)
                    handler.assertion = self.token()
                    request = urllib.request.Request(url, headers={'Cf-Access-Jwt-Assertion': handler.assertion})
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.headers['Referrer-Policy'], 'same-origin')
                    token = handler.csrf()
                    for assertion, origin, csrf, code in [
                        (handler.assertion, 'https://other.example.test', token, 403),
                        (handler.assertion, Handler.public_origin, 'wrong', 403),
                        (self.token(email=VIEW), Handler.public_origin, token, 403),
                    ]:
                        req = urllib.request.Request(url + '/control/review',
                              data=urllib.parse.urlencode(dict(csrf=csrf, project='sandbox', action='start')).encode(),
                              headers={'Origin': origin, 'Cf-Access-Jwt-Assertion': assertion})
                        with self.assertRaises(urllib.error.HTTPError) as failure:
                            urllib.request.urlopen(req)
                        self.assertEqual(failure.exception.code, code)
                        failure.exception.close()
                finally:
                    server.shutdown()
                    thread.join()


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state = executor.Store(self.root / 'control.db')
        self.rule = {'service': 'app', 'environment': 'development', 'actions': list(executor.ACTIONS), 'logs': True}
        self.policy = self.root / 'policy.json'
        self.write_policy({'sandbox': self.rule, 'vlyntro-crm': self.rule, 'customer-prod': {**self.rule, 'environment': 'production'}})
        self.access = SimpleNamespace(identity=lambda value: value if value in (OP, SECOND_OP, VIEW) else None, operators={OP, SECOND_OP})
        self.executor = executor.Executor(self.state, self.access, self.policy, self.root, operations=True)

    def write_policy(self, projects):
        self.policy.write_text(json.dumps({'projects': projects}))

    def request(self, route, auth=OP, **kwargs):
        return self.executor.handle({'route': route, 'assertion': auth, **kwargs})

    def confirm(self, action='stop', project='sandbox'):
        draft = self.request('review', project=project, action=action)
        return self.request('confirm', id=draft['id'], confirmation=f'{action.upper()} {project}')

    def test_production_and_unknown_projects_never_execute(self):
        for project in ('vlyntro-crm', 'customer-prod', 'unknown', 'sandbox;pwd'):
            with self.subTest(project=project), self.assertRaises(ControlError):
                self.request('review', project=project, action='stop')
        for action in ('delete', 'migrate'):
            with self.assertRaises(ControlError):
                self.request('review', project='sandbox', action=action)

    def test_read_only_identity_and_global_gate(self):
        self.assertEqual(self.request('overview', VIEW)['projects']['sandbox']['actions'], [])
        with self.assertRaisesRegex(ControlError, 'Operator role'):
            self.request('review', VIEW, project='sandbox', action='start')
        self.executor.operations = False
        with self.assertRaisesRegex(ControlError, 'unavailable'):
            self.confirm()

    def test_confirmation_is_actor_bound_single_use_and_audited(self):
        draft = self.request('review', project='sandbox', action='stop')
        for actor, phrase in [(SECOND_OP, 'STOP sandbox'), (OP, 'stop sandbox')]:
            with self.subTest(actor=actor), self.assertRaises(ControlError):
                self.request('confirm', actor, id=draft['id'], confirmation=phrase)
        for _ in range(2):
            self.assertEqual(self.request('confirm', id=draft['id'], confirmation='STOP sandbox'), draft['id'])
        with self.assertRaisesRegex(ControlError, 'active'):
            self.confirm('start')
        with patch('executor.execute', return_value={}) as run:
            self.assertTrue(self.executor.run_job())
            self.assertFalse(self.executor.run_job())
        self.assertEqual(run.call_count, 1)
        overview = self.state.overview()
        self.assertEqual(overview['jobs'][0]['status'], 'succeeded')
        self.assertEqual([e['event'] for e in overview['audit']], ['succeeded', 'running', 'queued'])

    def test_policy_revalidation_and_interrupted_jobs(self):
        job = self.confirm()
        self.write_policy({})
        with patch('executor.execute') as run:
            self.executor.run_job()
        run.assert_not_called()
        self.assertEqual(self.state.overview()['jobs'][0]['status'], 'failed')
        self.write_policy({'sandbox': self.rule})
        next_job = self.confirm('start')
        self.state.claim()
        self.state.recover_interrupted()
        self.assertEqual(self.state.overview()['jobs'][0]['status'], 'needs review')
        self.assertIsNone(self.state.claim())
        self.state.acknowledge(next_job)
        self.assertNotEqual(job, self.confirm('start'))

    def test_uncertain_mutation_blocks_retry_until_acknowledged(self):
        self.confirm('restart')
        with patch('executor.execute', side_effect=runtime.OutcomeUnknown('Docker could not confirm the change')):
            self.executor.run_job()
        self.assertEqual(self.state.overview()['jobs'][0]['status'], 'needs review')
        with self.assertRaisesRegex(ControlError, 'awaiting review'):
            self.confirm('restart')

    def test_archive_receipt_and_migration_plan(self):
        artifact = 'a' * 32
        self.confirm('archive')
        with patch('executor.execute', return_value={'backup': artifact, 'container': 'b' * 64}):
            self.executor.run_job()
        self.assertEqual(self.state.overview()['archives'], ['sandbox'])
        self.confirm('restore')
        with patch('executor.execute', return_value={}) as run:
            self.executor.run_job()
        self.assertEqual(run.call_args.args[-1]['backup'], artifact)
        self.assertEqual(self.state.overview()['archives'], [])
        with self.assertRaises(ControlError):
            self.request('migration', project='sandbox', destination='staging')
        self.request('register', host='staging', label='Recovery sandbox', environment='isolated')
        self.request('migration', project='sandbox', destination='staging')
        self.assertEqual(self.state.overview()['migrations'][0]['destination'], 'staging')

    def test_socket_requires_verified_identity(self):
        destination = self.root / 'socket'
        with socketserver.UnixStreamServer(str(destination), executor.RequestHandler) as server:
            server.executor = self.executor
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with self.assertRaisesRegex(ControlError, 'identity required'):
                    call(str(destination), 'spoofed', 'overview')
                self.assertIn('sandbox', call(str(destination), OP, 'overview')['projects'])
            finally:
                server.shutdown()
                thread.join()

    def test_compose_drift_and_log_redaction(self):
        path = str(self.policy.resolve())
        with patch('runtime.projects', return_value={'sandbox': [path]}), patch('runtime.configuration', return_value=b'{}'):
            with self.assertRaisesRegex(ControlError, 'changed'):
                runtime.compose_profile('sandbox', {**self.rule, 'files': [path], 'compose_sha256': 'a' * 64})
        self.assertEqual(runtime.redact_logs(b'working\nAuthorization: secret-data\nready'), 'working\n[sensitive line omitted]\nready')


if __name__ == '__main__':
    unittest.main()
