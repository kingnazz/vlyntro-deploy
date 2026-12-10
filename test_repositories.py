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
STATIC_ROOT = 'ops/reference-static'
NODE_ROOT = 'ops/reference-node'
WORKFLOW = '.github/workflows/reference-nextjs.yml'
STATIC_WORKFLOW = '.github/workflows/reference-static.yml'
NODE_WORKFLOW = '.github/workflows/reference-node.yml'
REF_IMAGE = 'ghcr.io/kingnazz/vlyntro-deploy-nextjs-reference@sha256:' + 'b' * 64
STATIC_IMAGE = 'ghcr.io/kingnazz/vlyntro-deploy-static-reference@sha256:' + 'c' * 64
NODE_IMAGE = 'ghcr.io/kingnazz/vlyntro-deploy-node-reference@sha256:' + 'd' * 64
CF_TOKEN = 'cf-token-' + 'x' * 30
GITHUB_TOKEN = 'github_pat_' + 'a' * 40
ADDRESS = '192.0.2.41'


def publisher(root):
    spec = importlib.util.spec_from_file_location('publisher_' + root.rsplit('-', 1)[1], ROOT / root / 'release.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reference = publisher(APP_ROOT)
static_reference = publisher(STATIC_ROOT)
node_reference = publisher(NODE_ROOT)


class GitHubRelease:
    """GitHub's branch, contents, workflow run, job and artifact APIs for one approved publisher."""

    def __init__(self, image=REF_IMAGE, framework='nextjs', revision=REVISION, run=RUN):
        self.framework = framework
        self.root, self.workflow_path, module, job = {
            'nextjs': (APP_ROOT, WORKFLOW, reference, 'Build and publish Next.js reference'),
            'node': (NODE_ROOT, NODE_WORKFLOW, node_reference, 'Build and publish Node.js reference'),
            'static': (STATIC_ROOT, STATIC_WORKFLOW, static_reference, 'Build and publish static reference')}[framework]
        self.module = module
        self.workflow = (ROOT / self.workflow_path).read_bytes()
        self.metadata = (ROOT / self.root / 'package.json').read_bytes()
        self.trust = {'repository_id': 1472467021, 'branch': 'main', 'workflow': self.workflow_path,
                      'blob': hashlib.sha1(f'blob {len(self.workflow)}\0'.encode() + self.workflow).hexdigest(),
                      'job': job, 'runner': 'vlyntro-deploy-mac-studio',
                      'label': 'vlyntro-deploy-mac-studio-linux-arm64', 'image': image.split('@')[0],
                      **({'framework': framework} if framework != 'nextjs' else {})}
        self.success = 'success'
        self.runner = self.trust['runner']
        self.calls = []
        self.publish(revision, run, image)

    def publish(self, revision, run, image):
        """A new commit on the approved branch with its own successful Mac Studio run."""
        self.revision, self.run = revision, run
        self.release = self.module.release(SOURCE, revision, run, image)
        self.archive = None
        self.bind = {'id': run, 'head_sha': revision, 'head_branch': 'main', 'repository_id': self.trust['repository_id'],
                     'head_repository_id': self.trust['repository_id']}

    @staticmethod
    def content(data):
        return 200, {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(data).decode()}

    def transport(self, method, url, token, body=None):
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path.removeprefix('/repos/' + SOURCE)
        self.calls.append((method, path, query))
        if path == '/branches/main':
            return 200, {'commit': {'sha': self.revision}}
        if path == f'/contents/{self.root}/package.json' and query.get('ref') == self.revision:
            return self.content(self.metadata)
        if path == '/contents/' + self.workflow_path and query.get('ref') == self.revision:
            return self.content(self.workflow)
        if path == '/actions/workflows/' + self.workflow_path.rsplit('/', 1)[1] + '/runs':
            repository = {'id': self.trust['repository_id']}
            return 200, {'workflow_runs': [{**self.bind, 'path': self.workflow_path, 'event': 'push', 'status': 'completed',
                                            'conclusion': self.success, 'run_attempt': 1, 'repository': repository,
                                            'head_repository': repository}]}
        if path == f'/actions/runs/{self.run}/attempts/1/jobs':
            return 200, {'jobs': [{'name': self.trust['job'], 'conclusion': 'success', 'head_sha': self.revision,
                                   'runner_name': self.runner, 'labels': [self.trust['label']], 'id': 400}]}
        if path == f'/actions/runs/{self.run}/artifacts':
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
                # A fixed timestamp keeps the bytes, and so the digest, identical across calls on a slow runner.
                archive.writestr(zipfile.ZipInfo('release.json', (2026, 1, 1, 0, 0, 0)), json.dumps(self.release),
                                 zipfile.ZIP_DEFLATED)
            trusted = stream.getvalue()
            if self.archive is None:
                self.archive = trusted
            name = repositories.FRAMEWORKS[self.framework]['artifact']
            if query.get('name') != name:
                return 200, {'artifacts': []}
            return 200, {'artifacts': [{'name': name, 'id': 500 + self.run, 'expired': False,
                                        'digest': 'sha256:' + hashlib.sha256(trusted).hexdigest(), 'workflow_run': self.bind}]}
        return 404, {}

    def download(self, path, token):
        if path != f'/repos/{SOURCE}/actions/artifacts/{500 + self.run}/zip':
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
        with self.assertRaisesRegex(ControlError, 'approved workflow publishes Next.js, but this directory is Static'):
            self.review()
        self.git.metadata = b'{"dependencies":{"express":"5"},"scripts":{"start":"node server.js"}}'
        with self.assertRaisesRegex(ControlError, 'approved workflow publishes Next.js, but this directory is Node.js server'):
            self.review()
        # A server without a start script, NestJS, or nothing Deploy builds.
        for metadata in (b'{"dependencies":{"express":"5"}}', b'{"dependencies":{"express":"5"},"scripts":{"start":" "}}',
                         b'{"dependencies":{"@nestjs/core":"11","express":"5"},"scripts":{"start":"node dist/main"}}',
                         b'{"dependencies":{"react":"19"}}'):
            with self.subTest(metadata=metadata):
                self.git.metadata = metadata
                with self.assertRaisesRegex(ControlError, 'supports Next.js apps, Node.js servers'):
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


    # Phase 6.2: static sites, runtime variables, reviewed updates and rollback -------------------------------

    def staged(self, review=None):
        """Deploy the reviewed release and complete DNS and authenticated HTTPS checks."""
        made = self.deploy_review(review or self.review())
        self.advance(5)
        self.report(made['project'])
        host = f'reference-stage-{made["instance"]}.apps.example'
        self.results['dns-check'] = {'ready': True, 'dns': {host: {'ready': True, 'addresses': ['8.8.8.8']}}}
        self.results['health-check'] = {'healthy': True, 'hosts': {host: {'certificate': 'public', 'status': 200, 'verified': True}}}
        self.advance()
        self.assertEqual('succeeded', self.deployment(made['instance'])['status'])
        return made

    def use(self, release):
        self.git = release
        self.h.executor.artifact_download = release.download
        self.h.executor.service_transport = lambda service: release.transport if service == 'GitHub' else self.cloudflare
        os.environ['VLYNTRO_REPOSITORY_POLICY'] = json.dumps({SOURCE: release.trust})

    def test_static_vite_site_is_reviewed_against_its_own_publisher_and_artifact(self):
        self.use(GitHubRelease(STATIC_IMAGE, framework='static'))
        review = self.review(root=STATIC_ROOT)
        self.assertEqual(('static', STATIC_IMAGE), (review['framework'], review['image']))
        artifacts = [query for _, path, query in self.git.calls if path.endswith('/artifacts')]
        self.assertEqual([repositories.FRAMEWORKS['static']['artifact']], [query['name'] for query in artifacts])
        page = pages_apps.repository_confirm(self.h.request('repository_review', review=review['review']), 'csrf', {})
        self.assertIn('Static site (Vite)', page)
        made = self.staged(review)
        view = self.h.request('app', instance=made['instance'])
        self.assertEqual(('static', 'Static site (Vite)'), (view['repository']['framework'], view['framework']))
        self.assertEqual([], view['secrets'])

    def test_node_server_is_reviewed_against_its_own_publisher_and_artifact(self):
        self.use(GitHubRelease(NODE_IMAGE, framework='node'))
        self.git.release['manifest']['env'] = {'API_BASE_URL': {'label': 'API base URL', 'supply': True, 'required': True,
                                                                'profiles': ['demo', 'production']}}
        review = self.review(root=NODE_ROOT)
        self.assertEqual(('node', NODE_IMAGE), (review['framework'], review['image']))
        artifacts = [query for _, path, query in self.git.calls if path.endswith('/artifacts')]
        self.assertEqual(['vlyntro-node-release'], [query['name'] for query in artifacts])
        page = pages_apps.repository_confirm(self.h.request('repository_review', review=review['review']), 'csrf', {})
        self.assertIn('Node.js server', page)
        made = self.staged(review)
        view = self.h.request('app', instance=made['instance'])
        self.assertEqual(('node', 'Node.js server'), (view['repository']['framework'], view['framework']))
        # A server takes operator-supplied runtime settings, like Next.js and unlike a static site.
        self.assertEqual([{'name': 'API_BASE_URL', 'label': 'API base URL', 'required': True, 'set': False}], view['secrets'])

    def test_every_framework_label_shows_on_the_pages(self):
        self.assertEqual({key: value['label'] for key, value in repositories.FRAMEWORKS.items()}, pages_apps.FRAMEWORK_LABELS)
        self.assertEqual(['nextjs', 'node', 'static'], list(repositories.FRAMEWORKS))  # Detection order: Next.js wins.

    def test_framework_evidence_cannot_be_swapped(self):
        self.use(GitHubRelease(STATIC_IMAGE, framework='static'))
        self.git.release['framework'] = 'nextjs'
        with self.assertRaisesRegex(ControlError, 'does not match'):
            self.review(root=STATIC_ROOT)
        # A Next.js policy never reads a static artifact, even from the same run.
        self.use(GitHubRelease(REF_IMAGE))
        self.git.framework = 'static'
        with self.assertRaisesRegex(ControlError, 'exactly one Next.js release artifact'):
            self.review()
        # Nor does a Node.js server policy accept Next.js evidence, though both listen on port 3000.
        self.use(GitHubRelease(NODE_IMAGE, framework='node'))
        self.git.release['framework'] = 'nextjs'
        with self.assertRaisesRegex(ControlError, 'does not match'):
            self.review(root=NODE_ROOT)

    def test_runtime_variables_are_operator_supplied_and_never_build_time(self):
        supplied = {'label': 'API base URL', 'supply': True, 'profiles': ['demo', 'production']}
        cases = (({'API_BASE_URL': supplied}, None), ({'NEXT_PUBLIC_API': supplied}, 'NEXT_PUBLIC_'),
                 ({'API_BASE_URL': {'value': 'https://api.example'}}, 'operator-supplied'),
                 ({'API_BASE_URL': {**supplied, 'profiles': ['production']}}, 'operator-supplied'))
        for env, error in cases:
            with self.subTest(env=env):
                self.git.release['manifest']['env'], self.git.archive = env, None
                if error:
                    with self.assertRaisesRegex(ControlError, error):
                        self.review()
                else:
                    self.assertEqual('nextjs', self.review()['framework'])
        self.use(GitHubRelease(STATIC_IMAGE, framework='static'))
        self.git.release['manifest']['env'] = {'API_BASE_URL': supplied}
        with self.assertRaisesRegex(ControlError, 'Static sites'):
            self.review(root=STATIC_ROOT)

    def test_runtime_variables_reach_the_staged_app_sealed_and_write_only(self):
        self.git.release['manifest']['env'] = {'API_BASE_URL': {'label': 'API base URL', 'supply': True, 'required': True,
                                                                'profiles': ['demo', 'production']}}
        made = self.staged()
        view = self.h.request('app', instance=made['instance'])
        self.assertEqual([{'name': 'API_BASE_URL', 'label': 'API base URL', 'required': True, 'set': False}], view['secrets'])
        self.results['configure'] = {'variables': ['API_BASE_URL'], 'detail': 'set'}
        self.h.request('app-secrets', instance=made['instance'], **{'secret.API_BASE_URL': 'https://api.internal.example'})
        self.drain()
        command = next(command for action, command in self.calls if action == 'configure')
        self.assertNotIn('api.internal.example', json.dumps(command))
        self.assertTrue(self.h.request('app', instance=made['instance'])['secrets'][0]['set'])
        with self.assertRaisesRegex(ControlError, 'not a variable'):
            self.h.request('app-secrets', instance=made['instance'], **{'secret.OTHER': 'x'})

    def test_production_packages_keep_supplied_values_production_only(self):
        import package
        manifest = json.loads(json.dumps(self.git.release['manifest']))
        manifest['name'] = 'reference-crm'
        manifest['env'] = {'API': {'label': 'API', 'supply': True, 'profiles': ['demo', 'production']}}
        with self.assertRaisesRegex(ControlError, 'production-only'):
            package.validate(manifest)

    def test_reviewed_update_then_rollback_to_a_release_this_app_ran(self):
        made = self.staged()
        instance, project = made['instance'], made['project']
        first = REVISION
        newer, image = 'd' * 40, REF_IMAGE.replace('b' * 64, 'e' * 64)
        with self.assertRaisesRegex(ControlError, 'already runs'):
            self.review(instance=instance)
        self.git.publish(newer, RUN + 1, image)
        with self.assertRaisesRegex(ControlError, 'repository, branch and directory'):
            self.review(instance=instance, root='')
        review = self.review(instance=instance)
        self.assertEqual(instance, review['update_of'])
        shown = self.h.request('repository_review', review=review['review'])
        self.assertEqual({'instance': instance, 'project': project, 'version': first, 'status': 'active'}, shown['current'])
        page = pages_apps.repository_confirm(shown, 'csrf', {})
        self.assertIn(f'UPDATE {project}', page)
        self.assertNotIn('Staging server', page)
        with self.assertRaisesRegex(ControlError, 'updates an existing application'):
            self.deploy_review(review)
        with self.assertRaisesRegex(ControlError, f'Type UPDATE {project}'):
            self.h.request('repository-update', review=review['review'], instance=instance)
        self.calls.clear()
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{newer}', 'detail': 'Updated'}
        self.h.request('repository-update', review=review['review'], instance=instance, confirmation=f'UPDATE {project}')
        with self.assertRaisesRegex(ControlError, 'not found|already'):
            self.h.request('repository-update', review=review['review'], instance=instance, confirmation=f'UPDATE {project}')
        self.drain()
        upgrade = next(command for action, command in self.calls if action == 'upgrade')
        self.assertEqual((newer, {'web': image}, False),
                         (upgrade['args']['manifest']['version'], upgrade['args']['manifest']['images'], upgrade['args']['rollback']))
        view = self.h.request('app', instance=instance)
        self.assertEqual((newer, newer, RUN + 1), (view['app']['version'], view['repository']['revision'], view['repository']['run']))
        self.assertEqual([(newer, True), (first, False)], [(item['revision'], item['current']) for item in view['releases']])
        shown = pages_apps.app_page(view, 'csrf', True)
        self.assertIn('Deploy a new commit', shown)
        self.assertIn('Roll back', shown)

        # Generic updates cannot move a repository app to an unreviewed commit; rollback returns to the one it ran.
        with self.assertRaisesRegex(ControlError, 'Review a new commit'):
            self.h.request('app-update', instance=instance, version=first)
        self.calls.clear()
        self.results['upgrade'] = {'package': f'{self.git.release["manifest"]["name"]}@{first}', 'detail': 'Rolled back'}
        self.h.request('app-rollback', instance=instance, confirmation=f'ROLL BACK {project}')
        self.drain()
        upgrade = next(command for action, command in self.calls if action == 'upgrade')
        self.assertEqual((first, {'web': REF_IMAGE}, True),
                         (upgrade['args']['manifest']['version'], upgrade['args']['manifest']['images'], upgrade['args']['rollback']))
        view = self.h.request('app', instance=instance)
        self.assertEqual((first, first), (view['app']['version'], view['repository']['revision']))
        kinds = [(item['kind'], item['status']) for item in view['deployments']]
        self.assertEqual([('rollback', 'succeeded'), ('update', 'succeeded'), ('deploy', 'succeeded')], kinds)

    def test_update_refuses_a_release_on_another_port(self):
        made = self.staged()
        self.git.publish('d' * 40, RUN + 1, REF_IMAGE.replace('b' * 64, 'e' * 64))
        self.git.release['manifest']['services']['web']['port'] = 3001
        with self.assertRaisesRegex(ControlError, 'different port'):
            self.review(instance=made['instance'])


class RepositoryAgentTests(unittest.TestCase):
    def test_foreign_edge_member_blocks_before_any_docker_change(self):
        project = 'dev-reference'
        inspection = [b'true', b'{"foreign":{"Name":"dev-other-web-1"}}', project.encode(), b'true']
        with patch('runtime.docker', side_effect=inspection), patch('runtime.mutate') as mutate:
            with self.assertRaisesRegex(ControlError, 'not isolated'):
                instances.edge({'caddy': {'container': 'proxy'}}, project, 'demo', repository_stage=True)
        mutate.assert_not_called()
