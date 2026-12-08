"""Connect GitHub: the read-only App, the repository list, operator approval and its use by repository reviews."""
import json
import os
import re
import time
import unittest
import urllib.parse
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

import github_app
import pages_apps
import test_console
import testkit
from control import ControlError
from test_applications import Base
from test_repositories import CF_TOKEN, GITHUB_TOKEN, SOURCE, WORKFLOW, Cloudflare, GitHubRelease

APP_ID = 4242
INSTALLATION = 77
REPOSITORY_ID = 1472467021
RUNNERS = json.dumps([{'runner': 'vlyntro-deploy-mac-studio', 'label': 'vlyntro-deploy-mac-studio-linux-arm64'},
                      {'runner': 'scout-mac-studio', 'label': 'scout-linux-arm64', 'repositories': ['vlyntro/scout']}])
PREFIXES = 'ghcr.io/kingnazz/'
RUNNER = 'vlyntro-deploy-mac-studio/vlyntro-deploy-mac-studio-linux-arm64'
IMAGE = 'ghcr.io/kingnazz/vlyntro-deploy-nextjs-reference'
JOB = 'Build and publish Next.js reference'


def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def listed(ident, name, **extra):
    return {'id': ident, 'full_name': name, 'private': True, 'fork': False, 'archived': False, 'default_branch': 'main',
            'pushed_at': '2026-12-01T10:00:00Z', **extra}


class FakeGitHub:
    """GitHub's App, installation and repository APIs in front of one approved publisher (GitHubRelease)."""

    def __init__(self, key, release):
        self.public, self.release = key.public_key(), release
        self.permissions = dict(github_app.PERMISSIONS)
        self.installations = [{'id': INSTALLATION, 'account': {'login': 'kingnazz', 'id': 9}, 'repository_selection': 'all'}]
        self.repositories = [listed(REPOSITORY_ID, 'kingnazz/vlyntro-deploy'), listed(5, 'kingnazz/notes', private=False),
                             listed(6, 'kingnazz/forked', fork=True)]
        self.workflows = [WORKFLOW, '.github/workflows/verify.yml']
        self.tokens, self.calls, self.down = [], [], False

    def __call__(self, method, url, token, body=None):
        parsed = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        path = parsed.path
        self.calls.append((method, path, query, token))
        if self.down:
            raise OSError('unreachable')
        if path.startswith('/app'):
            try:
                claims = jwt.decode(token, self.public, algorithms=['RS256'])
            except jwt.PyJWTError:
                return 401, {}
            if claims['iss'] != str(APP_ID) or claims['exp'] - claims['iat'] > 600:
                return 401, {}
            if path == '/app':
                return 200, {'id': APP_ID, 'permissions': self.permissions}
            if path == '/app/installations':
                return 200, self.installations
            if path == f'/app/installations/{INSTALLATION}/access_tokens' and method == 'POST':
                if body != {'permissions': github_app.PERMISSIONS}:
                    return 422, {}
                self.tokens.append(f'ghs_{len(self.tokens):036d}')
                return 201, {'token': self.tokens[-1], 'expires_at': '2026-12-08T00:00:00Z'}
            return 404, {}
        if token not in self.tokens and token != GITHUB_TOKEN:
            return 401, {}
        if path == '/installation/repositories':
            page = int(query.get('page', 1))
            size = int(query['per_page'])
            return 200, {'total_count': len(self.repositories), 'repositories': self.repositories[(page - 1) * size:page * size]}
        if path == f'/repos/{SOURCE}/contents/.github/workflows':
            if not self.workflows:
                return 404, {}
            return 200, [{'type': 'file', 'path': item, 'name': item.rsplit('/', 1)[1]} for item in self.workflows] + [
                {'type': 'dir', 'path': '.github/workflows/nested'}]
        return self.release.transport(method, url, token, body)


class GitHubTests(Base):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        super().setUp()
        self.git = GitHubRelease()
        self.github = FakeGitHub(self.key, self.git)
        self.cloudflare = Cloudflare()
        self.h.executor.service_transport = lambda service: self.github if service == 'GitHub' else self.cloudflare
        self.downloads = []
        self.h.executor.artifact_download = lambda path, token: (self.downloads.append(token), self.git.download(path, token))[1]
        env = patch.dict(os.environ, {'VLYNTRO_REPOSITORY_POLICY': '', 'VLYNTRO_APPLICATION_NAMESPACE': 'apps.example',
                                     'VLYNTRO_GITHUB_RUNNERS': RUNNERS, 'VLYNTRO_GITHUB_IMAGE_PREFIXES': PREFIXES})
        env.start()
        self.addCleanup(env.stop)
        self.h.request('server-update', host='vlyntro-core-01', address='8.8.8.8')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE servers SET environment='development' WHERE host='vlyntro-core-01'")
            caps = json.loads(db.execute("SELECT capabilities FROM telemetry WHERE server='vlyntro-core-01'").fetchone()[0])
            caps['repository_stage'] = True
            db.execute("UPDATE telemetry SET capabilities=? WHERE server='vlyntro-core-01'", (json.dumps(caps),))
        self.h.request('zone-connect', zone='apps.example', token=CF_TOKEN)

    def connect(self, **fields):
        return self.h.request('github-connect', **{'app_id': str(APP_ID), 'private_key': pem(self.key), **fields})

    def approve(self, auth=testkit.OP, **fields):
        draft = self.h.request('github-inspect', auth=auth, repository=str(REPOSITORY_ID), branch='main', workflow=WORKFLOW)
        return self.h.request('github-approve', auth=auth, **{
            'draft': draft['draft'], 'framework': 'nextjs', 'job': JOB, 'runner': RUNNER, 'image': IMAGE,
            'confirmation': f'APPROVE {SOURCE}', **fields})

    def review(self, **fields):
        return self.h.request('repository-review', **{'owner': 'kingnazz', 'repo': 'vlyntro-deploy', 'branch': 'main',
                                                      'root': 'ops/reference-nextjs', **fields})

    def repositories(self, auth=testkit.OP):
        return {item['name']: item for item in self.h.request('github', auth=auth)['repositories']}

    def test_connect_checks_the_key_the_app_and_its_read_only_permissions(self):
        with self.assertRaisesRegex(ControlError, 'whole private key'):
            self.connect(private_key='not a key')
        small = ec.generate_private_key(ec.SECP256R1())
        with self.assertRaisesRegex(ControlError, 'RSA'):
            self.connect(private_key=pem(small))
        with self.assertRaisesRegex(ControlError, 'refused the token'):
            self.connect(app_id='4243')
        self.github.permissions['contents'] = 'write'
        with self.assertRaisesRegex(ControlError, 'Remove these permissions on GitHub: contents'):
            self.connect()
        self.github.permissions = {'metadata': 'read', 'contents': 'read', 'actions': 'read', 'administration': 'read'}
        with self.assertRaisesRegex(ControlError, 'administration'):
            self.connect()
        self.github.permissions = {'metadata': 'read', 'contents': 'read'}
        with self.assertRaisesRegex(ControlError, 'read-only access to actions'):
            self.connect()
        self.github.permissions = dict(github_app.PERMISSIONS)
        self.github.installations = []
        with self.assertRaisesRegex(ControlError, 'Install the App'):
            self.connect()
        self.github.installations = [{'id': INSTALLATION, 'account': {'login': 'kingnazz', 'id': 9}, 'repository_selection': 'all'},
                                     {'id': 78, 'account': {'login': 'Vlyntro', 'id': 10}, 'repository_selection': 'selected'}]
        with self.assertRaisesRegex(ControlError, 'more than one account'):
            self.connect()
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.connect(auth=testkit.VIEW)
        self.assertIsNone(github_app.connection(self.h.executor))

        self.assertEqual({'account': 'kingnazz'}, self.connect(account='KingNazz'))
        with self.assertRaisesRegex(ControlError, 'already connected'):
            self.connect(account='kingnazz')
        with self.h.executor.store.connection() as db:
            dump = '\n'.join(db.iterdump())
        self.assertNotIn('PRIVATE KEY', dump)
        self.assertNotIn(pem(self.key).splitlines()[1], dump)
        view = self.h.request('github', auth=testkit.VIEW)
        self.assertEqual('all', view['connection']['selection'])
        self.assertEqual('', view['connection']['actor'])
        self.assertNotIn('secret', view['connection'])
        self.assertEqual(['kingnazz/forked', 'kingnazz/notes', 'kingnazz/vlyntro-deploy'], sorted(item['name'] for item in view['repositories']))
        self.assertEqual({'kingnazz/vlyntro-deploy': 'listed', 'kingnazz/notes': 'listed', 'kingnazz/forked': 'fork'},
                         {name: item['state'] for name, item in self.repositories().items()})
        events = [(row['event'], row['detail']) for row in self.h.request('audit')['entries'] if row['action'] == 'github']
        self.assertIn(('connected', f'App {APP_ID}, installation {INSTALLATION}, all repositories'), events)

    def test_new_repositories_appear_on_the_schedule_and_removed_ones_are_marked(self):
        self.connect()
        self.github.repositories.append(listed(7, 'kingnazz/brand-new'))
        github_app.tick(self.h.executor)
        self.assertNotIn('kingnazz/brand-new', self.repositories())  # Not due yet: every ten minutes.
        with self.h.executor.store.connection(write=True) as db:
            db.execute('UPDATE github_app SET synced=synced-600, attempted=attempted-600')
        github_app.tick(self.h.executor)
        self.assertEqual('listed', self.repositories()['kingnazz/brand-new']['state'])
        events = [row['project'] for row in self.h.request('audit')['entries'] if row['event'] == 'repository listed']
        self.assertEqual(['kingnazz/brand-new'], events)

        self.github.repositories = [item for item in self.github.repositories if item['id'] != 5]
        self.assertEqual({'repositories': 3, 'new': 0}, self.h.request('github-refresh'))
        self.assertEqual('removed', self.repositories()['kingnazz/notes']['state'])
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('github-refresh', auth=testkit.VIEW)

        # Many repositories: pages of 100, at most ten pages.
        self.github.repositories = [listed(1000 + index, f'kingnazz/repo-{index}') for index in range(1005)]
        self.h.request('github-refresh')
        self.assertEqual(1000, sum(1 for item in self.repositories().values() if item['present']))
        self.assertIn('first 1000 of 1005', github_app.connection(self.h.executor)['detail'])

    def test_listing_is_bounded_and_failures_are_recorded_not_raised_from_the_tick(self):
        self.github.repositories = [listed(REPOSITORY_ID, 'kingnazz/vlyntro-deploy'), listed(-1, 'kingnazz/negative'),
                                    listed(8, '../escape'), listed(9, 'a/b/c'), listed('10', 'kingnazz/text-id'),
                                    listed(11, 'kingnazz/<script>', default_branch='x' * 200), 'junk']
        self.connect()
        self.assertEqual(['kingnazz/vlyntro-deploy'], list(self.repositories()))
        self.github.down = True
        with self.h.executor.store.connection(write=True) as db:
            db.execute('UPDATE github_app SET synced=0, attempted=0')
        github_app.tick(self.h.executor)  # Must not raise into the other tick tasks.
        self.assertEqual('GitHub could not be reached', github_app.connection(self.h.executor)['detail'])
        calls = len(self.github.calls)
        github_app.tick(self.h.executor)
        self.assertEqual(calls, len(self.github.calls))  # A failed attempt waits ten minutes too.

    def test_listing_never_makes_a_repository_deployable(self):
        self.connect()
        with self.assertRaisesRegex(ControlError, 'no approved Mac Studio release workflow'):
            self.review()

    def test_approval_pins_the_exact_workflow_and_admin_listed_builder_then_reviews_use_the_app(self):
        self.connect()
        draft = self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main')
        shown = self.h.request('github_draft', draft=draft['draft'])
        self.assertEqual([WORKFLOW, '.github/workflows/verify.yml'], shown['workflows'])
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github_draft', auth=testkit.VIEW, draft=draft['draft'])
        page = pages_apps.github_draft(shown, 'csrf', {})
        self.assertIn('Read this workflow', page)

        draft = self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main', workflow=WORKFLOW)
        shown = self.h.request('github_draft', draft=draft['draft'])
        self.assertEqual(self.git.trust['blob'], shown['blob'])
        self.assertEqual([JOB], shown['jobs'])
        self.assertEqual(IMAGE.rsplit('/', 1)[0] + '/vlyntro-deploy', shown['image'])
        self.assertEqual(['vlyntro-deploy-mac-studio'], [item['runner'] for item in shown['runners']])  # Scout's runner is scoped.
        page = pages_apps.github_draft(shown, 'csrf', {})
        self.assertIn(self.git.trust['blob'], page)
        self.assertIn('Build and publish Next.js reference', page)  # The workflow text itself, escaped.
        self.assertIn(f'APPROVE {SOURCE}', page)
        self.assertNotIn('<script', page)

        base = {'draft': draft['draft'], 'framework': 'nextjs', 'job': JOB, 'runner': RUNNER, 'image': IMAGE,
                'confirmation': f'APPROVE {SOURCE}'}
        for field, value, error in (('runner', 'scout-mac-studio/scout-linux-arm64', 'administrator’s list'),
                                    ('runner', 'my-laptop/self-hosted', 'administrator’s list'),
                                    ('image', 'docker.io/kingnazz/app', 'allowed prefix'),
                                    ('image', 'ghcr.io/kingnazz/App', 'lowercase'),
                                    ('image', IMAGE + ':latest', 'without a tag'),
                                    ('framework', 'django', 'Next.js or static'),
                                    ('confirmation', 'APPROVE', f'Type APPROVE {SOURCE}')):
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ControlError, error):
                    self.h.request('github-approve', **{**base, field: value})
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('github-approve', auth=testkit.VIEW, **base)
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github-approve', **{**base, 'draft': 'f' * 16})

        self.assertEqual({'repository_id': REPOSITORY_ID}, self.h.request('github-approve', **base))
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github-approve', **base)  # A draft approves once.
        with self.h.executor.store.connection() as db:
            stored = json.loads(db.execute('SELECT policy FROM repository_approvals').fetchone()[0])
        self.assertEqual({**self.git.trust, 'framework': 'nextjs'}, stored)
        self.assertEqual('current', self.repositories()[SOURCE]['state'])
        detail = [row['detail'] for row in self.h.request('audit')['entries'] if row['event'] == 'approved'][0]
        self.assertIn(self.git.trust['blob'][:12], detail)
        self.assertIn('vlyntro-deploy-mac-studio', detail)

        # The review reads GitHub with the installation token: no pasted token, and the artifact too.
        release = self.review()
        self.assertEqual(stored['repository_id'], REPOSITORY_ID)
        used = {token for method, path, query, token in self.github.calls if path.startswith(f'/repos/{SOURCE}/actions')}
        self.assertEqual({self.github.tokens[-1]}, used)
        self.assertEqual([self.github.tokens[-1]], self.downloads)
        made = self.h.request('repository-deploy', review=release['review'], slug='reference', server='vlyntro-core-01')
        self.assertTrue(made['instance'])

    def test_workflow_change_revocation_and_reapproval_stop_reviews(self):
        self.connect()
        self.approve()
        pending = self.review()
        self.git.workflow += b'\n# changed\n'
        self.h.request('github-refresh')
        self.assertEqual('changed', self.repositories()[SOURCE]['state'])
        with self.assertRaisesRegex(ControlError, 'differs from the approved version'):
            self.review()
        data = self.h.request('github_repository', repository=str(REPOSITORY_ID))
        self.assertIn(('Release workflow unchanged since approval', False), data['checks'])
        self.assertIn('Review the new version', pages_apps.github_repository(data, 'csrf', True))

        # Approving the new version changes the policy digest, so the review made before is refused.
        self.approve()
        self.assertEqual('current', self.repositories()[SOURCE]['state'])
        with self.assertRaisesRegex(ControlError, 'policy changed'):
            self.h.request('repository-deploy', review=pending['review'], slug='reference', server='vlyntro-core-01')
        fresh = self.review()

        with self.assertRaisesRegex(ControlError, f'Type REVOKE {SOURCE}'):
            self.h.request('github-revoke', repository=str(REPOSITORY_ID), confirmation='REVOKE')
        self.h.request('github-revoke', repository=str(REPOSITORY_ID), confirmation=f'REVOKE {SOURCE}')
        with self.assertRaisesRegex(ControlError, 'no approved'):
            self.h.request('repository-deploy', review=fresh['review'], slug='reference', server='vlyntro-core-01')
        with self.assertRaisesRegex(ControlError, 'no approved'):
            self.review()
        self.assertEqual('listed', self.repositories()[SOURCE]['state'])

    def test_removing_a_runner_from_the_admin_list_stops_its_approvals(self):
        self.connect()
        self.approve()
        with patch.dict(os.environ, {'VLYNTRO_GITHUB_RUNNERS': '[]'}):
            with self.assertRaisesRegex(ControlError, 'no longer on the administrator’s list'):
                self.review()
            data = self.h.request('github_repository', repository=str(REPOSITORY_ID))
            self.assertIn(('Runner on the administrator’s list', False), data['checks'])
        with patch.dict(os.environ, {'VLYNTRO_GITHUB_IMAGE_PREFIXES': 'ghcr.io/vlyntro/'}):
            with self.assertRaisesRegex(ControlError, 'no longer on the administrator’s list'):
                self.review()
        with patch.dict(os.environ, {'VLYNTRO_GITHUB_RUNNERS': '{"runner": "x"}'}):
            self.assertEqual([], github_app.runners())
        self.review()

    def test_the_environment_entry_wins_and_cannot_be_changed_from_the_dashboard(self):
        self.connect()
        self.approve()
        administered = {**self.git.trust, 'image': 'ghcr.io/kingnazz/other'}
        with patch.dict(os.environ, {'VLYNTRO_REPOSITORY_POLICY': json.dumps({SOURCE: administered})}):
            self.assertEqual('administrator', self.repositories()[SOURCE]['state'])
            with self.assertRaisesRegex(ControlError, 'controller environment'):
                self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main')
            with self.assertRaisesRegex(ControlError, 'does not match'):
                self.review()  # The administrator's image is the one checked, not the approval's.
            data = self.h.request('github_repository', repository=str(REPOSITORY_ID))
            page = pages_apps.github_repository(data, 'csrf', True)
            self.assertIn('By an administrator', page)
            self.assertNotIn('github-inspect', page)
            self.assertNotIn('github-revoke', page)

    def test_forks_archived_and_unlisted_repositories_cannot_be_approved(self):
        self.connect()
        with self.assertRaisesRegex(ControlError, 'Forks and archived'):
            self.h.request('github-inspect', repository='6', branch='main')
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github-inspect', repository='999', branch='main')
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github-inspect', repository='1 OR 1=1', branch='main')
        self.github.workflows = []
        with self.assertRaisesRegex(ControlError, 'no .github/workflows folder'):
            self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main')
        with self.assertRaisesRegex(ControlError, 'workflow file in .github/workflows'):
            self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main', workflow='../../etc/passwd')

    def test_drafts_belong_to_their_operator_and_expire(self):
        self.connect()
        draft = self.h.request('github-inspect', repository=str(REPOSITORY_ID), branch='main', workflow=WORKFLOW)
        other = 'second@example.test'
        self.h.executor.access.operators = {testkit.OP, other}
        self.h.executor.access.identity = lambda value: value if value in (testkit.OP, testkit.VIEW, other) else None
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github_draft', auth=other, draft=draft['draft'])
        with self.h.executor.store.connection(write=True) as db:
            db.execute('UPDATE github_drafts SET expires=?', (int(time.time()) - 1,))
        with self.assertRaisesRegex(ControlError, 'not found'):
            self.h.request('github-approve', draft=draft['draft'], framework='nextjs', job=JOB, runner=RUNNER, image=IMAGE,
                           confirmation=f'APPROVE {SOURCE}')

    def test_disconnect_deletes_the_key_and_keeps_approvals(self):
        self.connect()
        self.approve()
        with self.assertRaisesRegex(ControlError, 'DISCONNECT GitHub'):
            self.h.request('github-disconnect', confirmation='yes')
        self.h.request('github-disconnect', confirmation='DISCONNECT GitHub')
        self.assertIsNone(github_app.connection(self.h.executor))
        self.assertEqual('', github_app.installation_token(self.h.executor))
        self.assertEqual('removed', self.repositories()[SOURCE]['state'])
        with self.assertRaisesRegex(ControlError, 'refused the token|no such resource'):
            self.review()  # No installation token any more: a pasted token is needed.
        self.review(token=GITHUB_TOKEN)

    def test_pages_show_state_and_hide_operator_controls_from_viewers(self):
        empty = pages_apps.github_list(self.h.request('github'), 'csrf', True)
        self.assertIn('GitHub is not connected', empty)
        settings = pages_apps.github_settings(self.h.request('github'), 'csrf', True)
        self.assertIn('name="private_key"', settings)
        self.assertIn('vlyntro-deploy-mac-studio (vlyntro-deploy-mac-studio-linux-arm64)', settings)
        self.connect()
        self.approve()
        for auth, operator in ((testkit.OP, True), (testkit.VIEW, False)):
            with self.subTest(operator=operator):
                listing = pages_apps.github_list(self.h.request('github', auth=auth), 'csrf', operator)
                self.assertIn('kingnazz/vlyntro-deploy', listing)
                self.assertIn('Approved', listing)
                self.assertIn('Not approved', listing)
                self.assertEqual(operator, 'github-refresh' in listing)
                data = self.h.request('github_repository', auth=auth, repository=str(REPOSITORY_ID))
                page = pages_apps.github_repository(data, 'csrf', operator)
                self.assertIn(self.git.trust['blob'], page)
                self.assertEqual(operator, 'github-revoke' in page)
                self.assertEqual(operator, testkit.OP in page)
                settings = pages_apps.github_settings(self.h.request('github', auth=auth), 'csrf', operator)
                self.assertNotIn('name="private_key"', settings)
                self.assertEqual(operator, 'github-disconnect' in settings)
        data = self.h.request('github_repository', repository='5')
        self.assertIn('Before it can deploy', pages_apps.github_repository(data, 'csrf', True))
        self.assertTrue(all(ok for _, ok in self.h.request('github_repository', repository=str(REPOSITORY_ID))['checks']))


def _console_methods():
    shared = vars(test_console.ConsoleTests)
    return {name: shared[name] for name in ('setUpClass', 'token', 'mint', 'setUp', 'fetch', 'csrf')}


class GitHubConsoleTests(unittest.TestCase):
    """The GitHub pages and forms over real HTTP, with the console's CSP, CSRF and field allowlist."""

    locals().update(_console_methods())

    def test_pages_and_forms(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        github = FakeGitHub(key, GitHubRelease())
        self.h.executor.service_transport = lambda service: github
        env = patch.dict(os.environ, {'VLYNTRO_GITHUB_RUNNERS': RUNNERS, 'VLYNTRO_GITHUB_IMAGE_PREFIXES': PREFIXES,
                                     'VLYNTRO_REPOSITORY_POLICY': ''})
        env.start()
        self.addCleanup(env.stop)
        form = {'csrf': self.csrf(), 'back': '/settings', 'app_id': str(APP_ID), 'private_key': pem(key)}
        self.assertEqual(400, self.fetch('/control/github-connect', data={**form, 'installation': '1'})[0])
        self.assertEqual(403, self.fetch('/control/github-connect', test_console.VIEW, data={**form, 'csrf': self.csrf(test_console.VIEW)})[0])
        status, body, headers = self.fetch('/control/github-connect', data={**form, 'app_id': '1'})
        self.assertEqual(409, status)
        self.assertNotIn('PRIVATE KEY', body)  # The key is never echoed back into the form.
        status, _, headers = self.fetch('/control/github-connect', data=form)
        self.assertEqual((303, '/settings?ok=github#github'), (status, headers['Location']))
        for path in ('/applications', '/applications/github', f'/applications/github/{REPOSITORY_ID}', '/settings'):
            for email in (test_console.OP, test_console.VIEW):
                with self.subTest(path=path, email=email):
                    status, body, headers = self.fetch(path, email)
                    self.assertEqual(200, status)
                    self.assertNotIn('<script', body)
                    self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
        self.assertIn('href="/applications/github"', self.fetch('/applications', test_console.VIEW)[1])
        self.assertEqual(404, self.fetch('/applications/github/424242')[0])
        status, _, headers = self.fetch('/control/github-inspect', data={'csrf': self.csrf(), 'back': f'/applications/github/{REPOSITORY_ID}',
                                                                        'repository': str(REPOSITORY_ID), 'branch': 'main'})
        self.assertEqual(303, status)
        draft = headers['Location']
        self.assertRegex(draft, r'^/applications/approve/[0-9a-f]{16}$')
        status, body, _ = self.fetch(draft)
        self.assertEqual(200, status)
        self.assertIn(WORKFLOW, body)
        self.assertEqual(404, self.fetch(draft, test_console.VIEW)[0])


if __name__ == '__main__':
    unittest.main()
