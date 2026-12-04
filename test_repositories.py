"""Repository release verification and owned DNS through the signed job path."""
import base64
import hashlib
import importlib.util
import io
import json
import os
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

import applications
import instances
import pages_apps
import repositories
import testkit
from control import ControlError
from test_applications import Base, Services, ZONE_ID

SOURCE = 'kingnazz/vlyntro-deploy'
REVISION = 'a' * 40
RUN = 321
ROOT = Path(__file__).resolve().parent
APP_ROOT = 'ops/reference-nextjs'
WORKFLOW = '.github/workflows/reference-nextjs.yml'
REF_IMAGE = 'ghcr.io/kingnazz/vlyntro-deploy-nextjs-reference@sha256:' + 'b' * 64
CF_TOKEN = 'cf-token-' + 'x' * 30
GITHUB_TOKEN = 'github_pat_' + 'a' * 40
ADDRESS = '192.0.2.41'
PUBLISHER = importlib.util.spec_from_file_location('reference_publisher', ROOT / APP_ROOT / 'release.py')
reference = importlib.util.module_from_spec(PUBLISHER)
PUBLISHER.loader.exec_module(reference)


class GitHubRelease:
    def __init__(self, image=REF_IMAGE):
        self.workflow = (ROOT / WORKFLOW).read_bytes()
        self.metadata = (ROOT / APP_ROOT / 'package.json').read_bytes()
        self.release = reference.release(SOURCE, REVISION, RUN, image)
        self.trust = {'repository_id': 1472467021, 'branch': 'main', 'workflow': WORKFLOW,
                      'blob': hashlib.sha1(f'blob {len(self.workflow)}\0'.encode() + self.workflow).hexdigest(),
                      'job': 'Build and publish Next.js reference', 'runner': 'vlyntro-deploy-mac-studio',
                      'label': 'vlyntro-deploy-mac-studio-linux-arm64', 'image': image.split('@')[0]}
        self.success = 'success'
        self.runner = self.trust['runner']
        self.archive = None
        self.bind = {'id': RUN, 'head_sha': REVISION, 'head_branch': 'main', 'repository_id': self.trust['repository_id'],
                     'head_repository_id': self.trust['repository_id']}
        self.calls = []

    @staticmethod
    def content(data):
        return 200, {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(data).decode()}

    def transport(self, method, url, token, body=None):
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path.removeprefix('/repos/' + SOURCE)
        self.calls.append((method, path, query))
        if path == '/branches/main':
            return 200, {'commit': {'sha': REVISION}}
        if path == f'/contents/{APP_ROOT}/package.json' and query.get('ref') == REVISION:
            return self.content(self.metadata)
        if path == '/contents/' + WORKFLOW and query.get('ref') == REVISION:
            return self.content(self.workflow)
        if path == '/actions/workflows/reference-nextjs.yml/runs':
            repository = {'id': self.trust['repository_id']}
            return 200, {'workflow_runs': [{**self.bind, 'path': WORKFLOW, 'event': 'push', 'status': 'completed',
                                            'conclusion': self.success, 'run_attempt': 1, 'repository': repository,
                                            'head_repository': repository}]}
        if path == f'/actions/runs/{RUN}/attempts/1/jobs':
            return 200, {'jobs': [{'name': self.trust['job'], 'conclusion': 'success', 'head_sha': REVISION,
                                   'runner_name': self.runner, 'labels': [self.trust['label']], 'id': 400}]}
        if path == f'/actions/runs/{RUN}/artifacts':
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('release.json', json.dumps(self.release))
            trusted = stream.getvalue()
            if self.archive is None:
                self.archive = trusted
            return 200, {'artifacts': [{'name': repositories.ARTIFACT, 'id': 500, 'expired': False,
                                        'digest': 'sha256:' + hashlib.sha256(trusted).hexdigest(), 'workflow_run': self.bind}]}
        return 404, {}

    def download(self, path, token):
        if path != '/repos/' + SOURCE + '/actions/artifacts/500/zip':
            raise AssertionError(path)
        return self.archive


class Cloudflare(Services):
    def __init__(self):
        super().__init__()
        self.lose_write = False
        self.rate_limited = False
        self.writes = 0

    def __call__(self, method, url, token, body=None):
        parsed = urllib.parse.urlsplit(url)
        if parsed.path != f'/client/v4/zones/{ZONE_ID}/dns_records':
            return super().__call__(method, url, token, body)
        if token != CF_TOKEN:
            return 403, {}
        if self.rate_limited:
            return 429, {}
        if method == 'POST':
            record = {**body, 'id': str(self.writes + 1).zfill(32)}
            self.records.append(record)
            self.writes += 1
            if self.lose_write:
                self.lose_write = False
                raise OSError('connection ended after create')
            return 201, {'success': True, 'result': record}
        if method == 'GET':
            name = dict(urllib.parse.parse_qsl(parsed.query))['name.exact']
            return 200, {'success': True, 'result': [record for record in self.records if record['name'] == name]}
        raise AssertionError(method)


class RepositoryTests(Base):
    def setUp(self):
        super().setUp()
        self.git = GitHubRelease()
        self.cloudflare = Cloudflare()
        self.h.executor.service_transport = lambda service: self.git.transport if service == 'GitHub' else self.cloudflare
        self.h.executor.artifact_download = self.git.download
        policy = patch.dict(os.environ, {'VLYNTRO_REPOSITORY_POLICY': json.dumps({SOURCE: self.git.trust}),
                                        'VLYNTRO_APPLICATION_NAMESPACE': 'apps.example'})
        policy.start()
        self.addCleanup(policy.stop)
        self.h.request('server-update', host='vlyntro-core-01', address='8.8.8.8')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE servers SET environment='development' WHERE host='vlyntro-core-01'")
            caps = json.loads(db.execute("SELECT capabilities FROM telemetry WHERE server='vlyntro-core-01'").fetchone()[0])
            caps['repository_stage'] = True
            db.execute("UPDATE telemetry SET capabilities=? WHERE server='vlyntro-core-01'", (json.dumps(caps),))
        self.h.request('zone-connect', zone='apps.example', token=CF_TOKEN)

    def review(self, **overrides):
        return self.h.request('repository-review', **{'owner': 'Kingnazz', 'repo': 'vlyntro-deploy', 'branch': 'main',
                              'root': APP_ROOT, 'token': GITHUB_TOKEN, **overrides})

    def deploy_review(self, review, **fields):
        return self.h.request('repository-deploy', review=review['review'], slug='reference', server='vlyntro-core-01', **fields)

    def test_rejects_failed_ci_and_unapproved_runner(self):
        self.git.success = 'failure'
        with self.assertRaisesRegex(ControlError, 'successful'):
            self.review()
        self.git.success, self.git.runner = 'success', 'GitHub Actions 1'
        with self.assertRaisesRegex(ControlError, 'approved Mac Studio runner'):
            self.review()

    def test_refuses_tampered_workflow_and_archive(self):
        self.git.workflow += b'\n'
        with self.assertRaisesRegex(ControlError, 'differs'):
            self.review()
        self.git.workflow = self.git.workflow[:-1]
        self.git.archive = b'tampered'
        with self.assertRaisesRegex(ControlError, 'digest did not match'):
            self.review()

    def test_refuses_mismatched_source_architecture_or_manifest(self):
        for field, value, error in (('commit', 'f' * 40, 'does not match'), ('platform', 'linux/arm64', 'does not match'),
                                    ('image', REF_IMAGE.replace('ghcr.io', 'example.org'), 'does not match')):
            with self.subTest(field=field):
                good = self.git.release[field]
                self.git.release[field], self.git.archive = value, None
                with self.assertRaisesRegex(ControlError, error):
                    self.review()
                self.git.release[field] = good
        self.git.archive = None
        self.git.release['manifest']['services']['web']['read_only'] = False
        with self.assertRaisesRegex(ControlError, 'read-only root'):
            self.review()

    def test_metadata_is_bounded_and_only_next_can_deploy(self):
        for root in ('../app', '/app', 'app/../api'):
            with self.subTest(root=root), self.assertRaisesRegex(ControlError, 'relative application'):
                self.review(root=root)
        self.git.metadata = b'{"dependencies":{"vite":"1"}}'
        with self.assertRaisesRegex(ControlError, 'supports Next.js'):
            self.review()
        self.git.metadata = b' ' * (repositories.MAX_FILE + 10)
        with self.assertRaisesRegex(ControlError, '128 KiB'):
            self.review()

    def test_only_operator_can_review_or_access_review_and_production_target_is_refused(self):
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.review(auth=testkit.VIEW)
        release = self.review()
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('repository_review', auth=testkit.VIEW, review=release['review'])
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE servers SET environment='production'")
        with self.assertRaisesRegex(ControlError, 'non-production'):
            self.deploy_review(release)

    def test_signed_deployment_requires_project_report_dns_and_authenticated_health(self):
        review = self.review()
        page = pages_apps.repository_confirm(self.h.request('repository_review', review=review['review']), 'csrf', {})
        self.assertIn('Deploy to staging', page)
        self.assertIn(REVISION, page)
        self.assertNotIn(GITHUB_TOKEN, page)
        self.drain()
        self.assertEqual([], self.calls)
        made = self.deploy_review(review, domain='custom.example')
        with self.assertRaisesRegex(ControlError, 'not found|already'):
            self.deploy_review(review)
        self.advance(5)
        instance_id = made['instance']
        hostname = f'reference-stage-{instance_id}.apps.example'
        self.assertEqual(['provision'], [action for action, _ in self.calls])
        provision = self.calls[0][1]['args']
        self.assertTrue(provision['instance']['repository_stage'])
        self.assertEqual({'app': hostname, 'custom': 'custom.example'}, provision['instance']['hostnames'])
        self.assertEqual([], self.cloudflare.records)
        self.report(made['project'])
        self.results['dns-check'] = {'ready': True, 'dns': {host: {'ready': True, 'addresses': ['8.8.8.8']}
                                                            for host in (hostname, 'custom.example')}}
        self.results['health-check'] = {'healthy': True, 'hosts': {hostname: {'certificate': 'public', 'status': 401}}}
        self.advance()
        self.assertEqual('running', self.step(instance_id, 'https')['status'])
        self.results['health-check'] = {'healthy': True, 'hosts': {
            host: {'certificate': 'public', 'status': 200, 'verified': True} for host in (hostname, 'custom.example')}}
        self.advance()
        self.assertEqual('succeeded', self.deployment(instance_id)['status'])
        view = self.h.request('app', instance=instance_id)
        self.assertEqual(review['manifest_digest'], view['repository']['manifest_digest'])
        self.assertEqual([(hostname, True), ('custom.example', True)], [(row['host'], row['ready']) for row in view['domains']])
        self.assertEqual([hostname], [record['name'] for record in self.cloudflare.records])
        shown = pages_apps.app_page(view, 'csrf', True)
        self.assertIn('Automatic staging', shown)
        self.assertIn('Public certificate', shown)
        login = self.h.request('reveal', instance=instance_id)
        with self.h.executor.store.connection() as db:
            contents = str(list(db.iterdump()))
        for secret in (GITHUB_TOKEN, CF_TOKEN, login['password']):
            self.assertNotIn(secret, contents)
        self.assertNotIn(login['password'], json.dumps(self.calls))
        self.assertFalse(any('password' in args for action, command in self.calls if action == 'health-check' for args in command['args']))

    def test_lost_cloudflare_response_recovers_owned_record_after_backoff(self):
        made = self.deploy_review(self.review())
        self.report(made['project'])
        self.cloudflare.rate_limited = True
        self.advance(6)
        step = self.step(made['instance'], 'dns')
        self.assertEqual(1, step['api_attempts'])
        self.assertEqual(0, self.cloudflare.writes)
        self.cloudflare.rate_limited, self.cloudflare.lose_write = False, True
        with patch('applications.now', return_value=step['retry_at'] + 1):
            self.advance(2)
        step = self.step(made['instance'], 'dns')
        self.assertEqual(2, step['api_attempts'])
        self.assertEqual(1, self.cloudflare.writes)
        with patch('applications.now', return_value=step['retry_at'] + 1):
            self.advance(3)
        self.assertEqual(1, self.cloudflare.writes)
        with self.h.executor.store.connection() as db:
            row = db.execute('SELECT record, marker FROM application_dns').fetchone()
        self.assertEqual(self.cloudflare.records[0]['id'], row['record'])
        self.assertEqual(self.cloudflare.records[0]['comment'], row['marker'])

    def test_external_record_at_the_same_address_is_never_adopted(self):
        host = 'external.apps.example'
        self.cloudflare.records.append({'name': host, 'type': 'A', 'content': ADDRESS, 'id': 'e' * 32,
                                        'proxied': False, 'comment': ''})
        with self.assertRaisesRegex(ControlError, 'conflicting'):
            applications.ensure_owned_record(self.h.executor, 'test-instance', host, ADDRESS)
        self.assertEqual(0, self.cloudflare.writes)
        with self.h.executor.store.connection() as db:
            self.assertEqual('', db.execute('SELECT record FROM application_dns').fetchone()[0])


class RepositoryAgentTests(unittest.TestCase):
    def test_foreign_edge_member_blocks_before_any_docker_change(self):
        project = 'dev-reference'
        inspection = [b'true', b'{"foreign":{"Name":"dev-other-web-1"}}', project.encode(), b'true']
        with patch('runtime.docker', side_effect=inspection), patch('runtime.mutate') as mutate:
            with self.assertRaisesRegex(ControlError, 'not isolated'):
                instances.edge({'caddy': {'container': 'proxy'}}, project, 'demo', repository_stage=True)
        mutate.assert_not_called()
