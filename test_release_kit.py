"""The release kit: the generated workflow produces evidence Deploy accepts, detection reads what it should and nothing
more, and the AI suggestion is held to a fixed shape."""
import http.server
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

import github_app
import release_kit
import repositories
from control import ControlError

HERE = pathlib.Path(__file__).resolve().parent
REPO = 'KingNazz/Field-Notes'
LABEL = release_kit.runner_name(REPO)
IMAGE = 'ghcr.io/kingnazz/field-notes'
SHA = 'a' * 40
DIGEST = IMAGE + '@sha256:' + 'b' * 64


def release_script(text):
    """The Python heredoc the workflow runs on the Mac Studio, as the shell would pass it."""
    body = text.split("<<'PY'\n", 1)[1].split('\n          PY\n', 1)[0]
    return textwrap.dedent(body)


def run_release(text, repository=REPO):
    env = {'PATH': os.environ.get('PATH', ''), 'GITHUB_REPOSITORY': repository, 'GITHUB_SHA': SHA, 'GITHUB_RUN_ID': '777',
           'PINNED': DIGEST}
    with tempfile.TemporaryDirectory() as folder:
        result = subprocess.run([sys.executable, '-I', '-'], input=release_script(text), capture_output=True, text=True,
                                env=env, cwd=folder, check=True)
    return json.loads(result.stdout)


class WorkflowTests(unittest.TestCase):
    def test_each_template_writes_a_release_the_review_accepts(self):
        for framework in release_kit.PORTS:
            with self.subTest(framework=framework):
                text = release_kit.workflow(REPO, 'main', framework, LABEL, IMAGE)
                self.assertIsNone(re.search(r'@[A-Z]+@', text))  # No placeholder left behind.
                self.assertEqual([release_kit.JOB], github_app.job_names(text))
                self.assertIn(f"github.repository == '{REPO}'", text)
                self.assertIn("github.actor == 'KingNazz' && github.triggering_actor == 'KingNazz'", text)
                self.assertIn(f'runs-on: {LABEL}\n', text)
                self.assertIn(f'name: vlyntro-{framework}-release\n', text)
                release = run_release(text)
                self.assertEqual({'repository': REPO.lower(), 'commit': SHA, 'run': 777, 'image': DIGEST, 'root': '',
                                  'framework': framework, 'platform': 'linux/amd64'},
                                 {key: value for key, value in release.items() if key != 'manifest'})
                manifest = repositories.release_manifest(REPO, SHA, DIGEST, release['manifest'], framework)
                self.assertEqual(repositories.package_name(REPO), manifest['name'])
                self.assertEqual(release_kit.PORTS[framework], manifest['services']['web']['port'])

    def test_only_an_unchanged_template_matches(self):
        text = release_kit.workflow(REPO, 'main', 'static', LABEL, IMAGE)
        self.assertEqual(('static', LABEL), release_kit.match(text, REPO, 'main', ['other', LABEL], IMAGE))
        for changed in (text + '\n', text.replace('--memory 256m', '--memory 2g'), text.replace('main', 'dev')):
            self.assertIsNone(release_kit.match(changed, REPO, 'main', [LABEL], IMAGE))
        self.assertIsNone(release_kit.match(text, REPO, 'main', ['other'], IMAGE))
        self.assertIsNone(release_kit.match(text, REPO, 'main', [LABEL], 'ghcr.io/kingnazz/other'))
        self.assertIsNone(release_kit.match(text, 'kingnazz/other', 'main', [LABEL], IMAGE))

    def test_the_kit_matches_the_reference_apps(self):
        self.assertEqual((HERE / 'ops/reference-static/serve.mjs').read_text(), release_kit.SERVE)
        self.assertEqual((HERE / 'ops/reference-nextjs/app/health/route.js').read_text(), release_kit.NEXT_HEALTH)
        for framework in release_kit.PORTS:
            reference = (HERE / f'ops/reference-{framework}/Dockerfile').read_text()
            self.assertIn(release_kit.NODE_IMAGE, reference)
            self.assertIn(f'EXPOSE {release_kit.PORTS[framework]}', release_kit.DOCKERFILES[framework])
            reference_workflow = (HERE / f'.github/workflows/reference-{framework}.yml').read_text()
            for action in (release_kit.CHECKOUT, release_kit.BUILDX, release_kit.UPLOAD):
                self.assertIn(action, reference_workflow)
        self.assertIn(release_kit.WORKFLOW_PATH, release_kit.instructions(REPO, 'nextjs'))
        self.assertEqual(['Dockerfile', '.dockerignore', 'serve.mjs'], [path for path, _ in release_kit.files('static')])

    def test_runner_name_follows_the_mac_studio_provisioner(self):
        self.assertEqual('ci-kingnazz-field-notes-' + __import__('hashlib').sha256(b'kingnazz/field-notes').hexdigest()[:10] + '-arm64',
                         release_kit.runner_name(REPO))
        self.assertLessEqual(len(release_kit.runner_name('a' * 39 + '/' + 'b' * 100)), 60)


NEXT = {'package.json': json.dumps({'scripts': {'build': 'next build', 'start': 'next start'}, 'engines': {'node': '>=22'},
                                    'dependencies': {'next': '16.0.0', 'react': '19.0.0'}}),
        'next.config.mjs': "export default { output: 'standalone' };",
        'Dockerfile': 'FROM node\nEXPOSE 3000\n',
        '.env.example': 'DATABASE_URL=postgres://user:hunter2@db/app\nNEXT_PUBLIC_SITE=https://x\n# comment\nexport API_KEY=\nbad name=1\n'}


class DetectionTests(unittest.TestCase):
    def test_a_ready_nextjs_app_only_needs_the_workflow(self):
        names = ['package.json', 'package-lock.json', 'next.config.mjs', 'Dockerfile', '.env.example', 'app', 'public']
        result = release_kit.detect(names, NEXT)
        self.assertEqual(('nextjs', True, True, 'npm', 3000, 'Node.js >=22'),
                         (result['framework'], result['supported'], result['sure'], result['package_manager'], result['port'],
                          result['runtime']))
        self.assertEqual(['DATABASE_URL', 'API_KEY'], result['env'])
        self.assertEqual(['NEXT_PUBLIC_SITE'], result['build_env'])
        self.assertNotIn('hunter2', json.dumps(result))  # Names only, never values.
        # DATABASE_URL means PostgreSQL, which the release must declare (Phase 8).
        self.assertEqual([release_kit.WORKFLOW_PATH], [item for item in result['missing'] if 'vlyntro.json' not in item])
        self.assertIn('vlyntro.json declaring the PostgreSQL database and its migrate command (uses DATABASE_URL)', result['missing'])
        text = release_kit.workflow(REPO, 'main', 'nextjs', LABEL, IMAGE)
        declared = {**NEXT, 'vlyntro.json': json.dumps({'schema': 'vlyntro.app/v1', 'database': {'engine': 'postgres', 'version': '17'},
                                                        'migrate': {'command': ['node', 'migrate.mjs']}})}
        done = release_kit.detect(names + ['.github', 'vlyntro.json'], declared, text, ('nextjs', LABEL))
        self.assertEqual('PostgreSQL 17', done['data']['database'])
        self.assertEqual(('template', []), (done['workflow'], done['missing']))
        self.assertEqual('custom', release_kit.detect(names, NEXT, text + '#', None)['workflow'])

    def test_what_is_missing_and_what_is_unsure(self):
        bare = release_kit.detect(['package.json'], {'package.json': json.dumps({'dependencies': {'next': '1'}})})
        self.assertEqual(["next.config with output: 'standalone'", 'package-lock.json (npm)', 'Dockerfile',
                          release_kit.WORKFLOW_PATH], bare['missing'])
        static = release_kit.detect(['package.json', 'package-lock.json'],
                                    {'package.json': json.dumps({'scripts': {'build': 'vite build'}, 'devDependencies': {'vite': '7'}})})
        self.assertEqual(('static', True, True, 8080), (static['framework'], static['supported'], static['sure'], static['port']))
        self.assertIn('serve.mjs', static['missing'])
        server = release_kit.detect(['package.json'], {'package.json': json.dumps({'dependencies': {'vite': '7', 'express': '5'}})})
        self.assertEqual(('static', False), (server['framework'], server['sure']))
        remix = release_kit.detect(['package.json'], {'package.json': json.dumps({'dependencies': {'@remix-run/node': '2', 'vite': '7'}})})
        self.assertEqual(('other', 'Remix', False, True), (remix['framework'], remix['label'], remix['supported'], remix['sure']))
        django = release_kit.detect(['requirements.txt'], {'requirements.txt': 'Django==5.2\n'})
        self.assertEqual(('python', 'Django', True), (django['framework'], django['label'], django['sure']))
        for names, texts in (([], {}), (['Dockerfile'], {'Dockerfile': 'EXPOSE 9000'}), (['package.json'], {'package.json': '{'})):
            with self.subTest(names=names):
                self.assertFalse(release_kit.detect(names, texts)['sure'])
        self.assertEqual(9000, release_kit.detect(['Dockerfile'], {'Dockerfile': 'EXPOSE 9000'})['port'])
        prisma = release_kit.detect(['package.json'], {'package.json': json.dumps({'dependencies': {'next': '1', '@prisma/client': '6'}})})
        self.assertEqual('Prisma', prisma['database'])
        self.assertTrue(any('uses Prisma' in item for item in prisma['missing']))
        mongo = release_kit.detect(['package.json', '.env.example'], {'package.json': json.dumps({'dependencies': {'next': '1', 'mongoose': '8'}}),
                                                                     '.env.example': 'DATABASE_URL=\n'})
        self.assertFalse(any('vlyntro.json' in item for item in mongo['missing']))
        self.assertTrue(any('MongoDB' in item for item in mongo['notes']))
        broken = release_kit.detect(['package.json', 'vlyntro.json'], {'package.json': json.dumps({'dependencies': {'next': '1'}}),
                                                                      'vlyntro.json': '{"schema": "vlyntro.app/v1", "image": "x"}'})
        self.assertIn('A valid vlyntro.json: unsupported keys: image', broken['missing'])
        self.assertIsNone(release_kit.bounded(b'x' * (release_kit.MAX_FILE + 1)))
        self.assertIsNone(release_kit.bounded(b'\xff'))


class SuggestionTests(unittest.TestCase):
    def answer(self, **changes):
        data = {'framework': 'nextjs', 'summary': 'A Next.js app.', 'root': 'web', 'package_manager': 'npm',
                'build_command': 'next build', 'start_command': 'next start', 'port': 3000,
                'runtime_env': ['DATABASE_URL', 'bad name'], 'build_env': ['NEXT_PUBLIC_SITE'],
                'changes': ['Add a Dockerfile'] * 12, 'confidence': 'medium', **changes}
        return json.dumps(data)

    def test_the_answer_is_bounded_and_checked(self):
        result = release_kit.suggestion(self.answer(summary='x' * 900 + '\x07'), repositories.ROOT)
        self.assertEqual(400, len(result['summary']))
        self.assertEqual(['DATABASE_URL'], result['env'])
        self.assertEqual(8, len(result['changes']))
        self.assertEqual('web', result['root'])
        self.assertEqual('', release_kit.suggestion(self.answer(root='../etc'), repositories.ROOT)['root'])
        self.assertEqual(0, release_kit.suggestion(self.answer(port=70000), repositories.ROOT)['port'])
        for bad in ('not json', json.dumps({'framework': 'nextjs'}), json.dumps([1]), self.answer()[:-1] + ', "extra": 1}'):
            with self.assertRaisesRegex(ControlError, 'unreadable suggestion'):
                release_kit.suggestion(bad, repositories.ROOT)

    def test_what_is_sent_never_includes_env_values(self):
        sent = release_kit.scan_files(['package.json', '.env.example', '.env'], NEXT)
        self.assertIn('DATABASE_URL=\n', sent)
        self.assertNotIn('hunter2', sent)
        self.assertIn('<file name="package.json">', sent)
        self.assertEqual(0.0008, round(release_kit.cost(6000, 400), 6))


class FakeAnthropic(http.server.BaseHTTPRequestHandler):
    """The Messages API, enough for one structured-output request."""
    requests, reply = [], None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        type(self).requests.append((self.path, dict(self.headers), body))
        status, payload = type(self).reply
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class AskTests(unittest.TestCase):
    """release_kit.ask with the real SDK against a local stand-in for the API: the request and the error mapping."""

    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeAnthropic)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join()))
        env = mock.patch.dict(os.environ, {'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{self.server.server_port}'})
        env.start()
        self.addCleanup(env.stop)
        for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_PROFILE'):
            os.environ.pop(name, None)  # Only the sealed key may authenticate.
        FakeAnthropic.requests = []

    def message(self, stop='end_turn', text='{"framework": "unknown"}'):
        return 200, {'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': release_kit.MODEL, 'stop_reason': stop,
                     'stop_sequence': None, 'content': [{'type': 'text', 'text': text}],
                     'usage': {'input_tokens': 1234, 'output_tokens': 56}}

    def test_one_structured_request_to_haiku(self):
        FakeAnthropic.reply = self.message()
        self.assertEqual(('{"framework": "unknown"}', 1234, 56), release_kit.ask('sk-ant-test', 'system', 'files'))
        (path, headers, body), = FakeAnthropic.requests
        self.assertEqual('/v1/messages', path)
        sent = {key.lower(): value for key, value in headers.items()}
        self.assertIn('sk-ant-test', (sent.get('x-api-key'), sent.get('authorization', '').removeprefix('Bearer ')))
        self.assertEqual((release_kit.MODEL, release_kit.MAX_TOKENS, 'system', [{'role': 'user', 'content': 'files'}]),
                         (body['model'], body['max_tokens'], body['system'], body['messages']))
        self.assertEqual({'effort': 'low', 'format': {'type': 'json_schema', 'schema': release_kit.SCHEMA}}, body['output_config'])

    def test_refusals_cut_offs_and_errors_become_plain_messages(self):
        for reply, error in ((self.message('refusal'), 'declined'), (self.message('max_tokens'), 'cut off'),
                             ((401, {'type': 'error', 'error': {'type': 'authentication_error', 'message': 'bad'}}), 'refused the API key'),
                             ((400, {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'bad'}}), r'refused the request \(400\)')):
            with self.subTest(error=error):
                FakeAnthropic.reply = reply
                with self.assertRaisesRegex(ControlError, error):
                    release_kit.ask('sk-ant-test', 'system', 'files')


if __name__ == '__main__':
    unittest.main()
