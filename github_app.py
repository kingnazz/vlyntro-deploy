"""Connect GitHub: a private, read-only GitHub App lists the owner's repositories; operators approve which may deploy.

The owner creates the App on GitHub and pastes its ID and private key in Settings. Deploy seals the key like the
Cloudflare token and mints one-hour installation tokens limited to read-only metadata, contents and Actions. The
controller tick re-lists the installation's repositories every ten minutes; nothing reaches Deploy from GitHub.

Listing never means trust. An operator approves a repository by reading its release workflow at an exact commit and
typing a confirmation. The approval pins the same fields as the administrator's ``VLYNTRO_REPOSITORY_POLICY`` entry
(repository ID from GitHub, branch, workflow path and blob, job, runner, label, image, framework). The runner and the
image prefix can only be chosen from administrator lists in the controller environment (``VLYNTRO_GITHUB_RUNNERS``,
``VLYNTRO_GITHUB_IMAGE_PREFIXES``), and an environment entry for a repository always wins over a dashboard approval.
"""
import datetime
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import applications
import package
import repositories
from control import ControlError

APP_ID = re.compile(r'[1-9][0-9]{0,11}')
TOKEN = re.compile(r'[A-Za-z0-9_]{20,255}')
RUNNER = re.compile(r'[A-Za-z0-9._-]{1,100}')
PREFIX = re.compile(r'[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/(?:[a-z0-9][a-z0-9._-]*/)*')
PERMISSION = re.compile(r'[a-z_]{1,60}')
JOB = re.compile(r'[^\x00-\x1f\x7f]{1,100}')
# The only permissions the App may have, all read-only. Installation tokens are narrowed to exactly these.
PERMISSIONS = {'metadata': 'read', 'contents': 'read', 'actions': 'read'}
SYNC_EVERY = 600
PAGES = 10
PER_PAGE = 100
DRAFT_LIFETIME = 900
TOKEN_LIFETIME = 50 * 60
MAX_KEY = 8192
MAX_WORKFLOWS = 50
SEAL = ('github-app', 'installation')
STATES = {'current': 'Approved', 'changed': 'Workflow changed', 'missing': 'Workflow not found', 'unknown': 'Approved (not checked)'}


def now():
    return int(time.time())


def audit(executor, db, actor, project, event, detail=''):
    applications.audit(executor, db, actor, 'controller', project, 'github', event, detail)


# Administrator lists --------------------------------------------------------------------------------------------

def runners():
    """``VLYNTRO_GITHUB_RUNNERS``: a JSON list of {"runner", "label", optional "repositories"}. Malformed means none."""
    try:
        items = json.loads(os.environ.get('VLYNTRO_GITHUB_RUNNERS') or '[]')
        if not isinstance(items, list):
            raise ValueError
        result = []
        for item in items:
            runner, label, scope = item['runner'], item['label'], item.get('repositories')
            if not (isinstance(runner, str) and RUNNER.fullmatch(runner) and isinstance(label, str) and RUNNER.fullmatch(label)):
                raise ValueError
            if scope is not None and (not isinstance(scope, list) or not all(isinstance(name, str) for name in scope)):
                raise ValueError
            result.append({'runner': runner, 'label': label,
                           'repositories': None if scope is None else sorted(name.lower() for name in scope)})
        return result
    except (ValueError, TypeError, KeyError):
        return []


def image_prefixes():
    """``VLYNTRO_GITHUB_IMAGE_PREFIXES``: comma-separated registry prefixes ending in a slash."""
    found = [item.strip() for item in os.environ.get('VLYNTRO_GITHUB_IMAGE_PREFIXES', '').split(',')]
    return [item for item in found if PREFIX.fullmatch(item)]


def runners_for(repository):
    return [item for item in runners() if item['repositories'] is None or repository.lower() in item['repositories']]


def runner_allowed(repository, runner, label):
    return any(item['runner'] == runner and item['label'] == label for item in runners_for(repository))


def image_allowed(image):
    """A lowercase registry/repository under an allowed prefix, with no tag or digest: the release pins the digest."""
    return (isinstance(image, str) and package.DIGEST_IMAGE.fullmatch(image + '@sha256:' + '0' * 64) is not None
            and image == image.lower() and ':' not in image.rsplit('/', 1)[-1]
            and any(image.startswith(prefix) and len(image) > len(prefix) for prefix in image_prefixes()))


def approved_policy(executor, repository):
    """The operator's approval for a repository, if its runner and image are still on the administrator's lists.

    None when there is no approval. The environment entry, when present, wins in repositories.policy()."""
    with executor.store.connection() as db:
        row = db.execute('SELECT policy FROM repository_approvals WHERE repository=?', (repository.lower(),)).fetchone()
    if not row:
        return None
    entry = json.loads(row[0])
    if repositories.administered(repository) is None and not (
            runner_allowed(repository, entry.get('runner'), entry.get('label')) and image_allowed(entry.get('image'))):
        raise ControlError('The approved runner or image is no longer on the administrator’s list. Approve the repository again.')
    return entry


# The App and its installation ------------------------------------------------------------------------------------

def connection(executor):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM github_app WHERE id=1').fetchone()
    return dict(row) if row else None


def api(executor, method, path, bearer, query=None, body=None, ok=(200,), kind=dict):
    result = applications.call(executor, 'GitHub', applications.GITHUB, method, path, bearer, body=body, query=query, ok=ok)
    if not isinstance(result, kind):
        raise ControlError('GitHub returned an unreadable response')
    return result


def private_key(raw):
    raw = raw.replace('\r\n', '\n').strip() if isinstance(raw, str) else ''
    if not raw or len(raw) > MAX_KEY or not raw.startswith('-----BEGIN'):
        raise ControlError('Paste the whole private key (.pem) GitHub generated for the App')
    try:
        key = serialization.load_pem_private_key(raw.encode(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ControlError('Paste the whole private key (.pem) GitHub generated for the App') from None
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ControlError('GitHub App keys are RSA keys of at least 2048 bits')
    return raw + '\n'


def app_jwt(app_id, key):
    """GitHub accepts App JWTs for at most ten minutes; issued a minute early for clock drift."""
    issued = now()
    return jwt.encode({'iat': issued - 60, 'exp': issued + 540, 'iss': str(app_id)}, key, algorithm='RS256')


def mint(executor, installation, bearer):
    result = api(executor, 'POST', f'/app/installations/{int(installation)}/access_tokens', bearer,
                 body={'permissions': PERMISSIONS}, ok=(201,))
    token = result.get('token')
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ControlError('GitHub returned an unreadable installation token')
    return token


def installation_token(executor):
    """A one-hour, read-only installation token (cached for 50 minutes), or '' when GitHub is not connected."""
    row = connection(executor)
    if not row:
        return ''
    cached = getattr(executor, 'github_token', None)
    if cached and cached[0] == (row['app_id'], row['installation']) and cached[2] > time.monotonic():
        return cached[1]
    key = applications.unseal(executor, *SEAL, row['secret'])
    token = mint(executor, row['installation'], app_jwt(row['app_id'], key))
    executor.github_token = ((row['app_id'], row['installation']), token, time.monotonic() + TOKEN_LIFETIME)
    return token


def token_for(executor, repository):
    """The installation token when the repository is listed by the connected installation, else ''."""
    with executor.store.connection() as db:
        listed = db.execute('SELECT 1 FROM github_repositories WHERE lower(name)=? AND present=1',
                            (repository.lower(),)).fetchone()
    return installation_token(executor) if listed else ''


def checked_permissions(granted):
    if not isinstance(granted, dict) or not all(isinstance(name, str) and PERMISSION.fullmatch(name) for name in granted):
        raise ControlError('GitHub returned unreadable App permissions')
    extra = sorted(name for name, level in granted.items() if PERMISSIONS.get(name) != level)
    if extra:
        raise ControlError('The App may only read metadata, contents and Actions. Remove these permissions on GitHub: '
                           + ', '.join(extra[:8]))
    missing = sorted(set(PERMISSIONS) - set(granted))
    if missing:
        raise ControlError('Give the App read-only access to ' + ', '.join(missing) + ' on GitHub')
    return dict(sorted(granted.items()))


def connect(executor, actor, request):
    app_id = applications.text(request, 'app_id', 12, True)
    account = applications.text(request, 'account', 39).lower()
    if not APP_ID.fullmatch(app_id):
        raise ControlError('Enter the App ID shown on the GitHub App’s settings page')
    if account and not applications.OWNER.fullmatch(account):
        raise ControlError('Enter the GitHub account the App is installed on, for example kingnazz')
    key = private_key(request.get('private_key'))
    if connection(executor):
        raise ControlError('GitHub is already connected. Disconnect it before connecting another App.')
    bearer = app_jwt(app_id, key)
    app = api(executor, 'GET', '/app', bearer)
    if app.get('id') != int(app_id):
        raise ControlError('This key belongs to a different GitHub App')
    granted = checked_permissions(app.get('permissions'))
    found = api(executor, 'GET', '/app/installations', bearer, query={'per_page': 100}, kind=list)
    matches = [item for item in found if isinstance(item, dict) and isinstance(item.get('account'), dict)
               and (not account or str(item['account'].get('login', '')).lower() == account)]
    if not matches:
        raise ControlError('Install the App on your GitHub account first')
    if len(matches) > 1:
        raise ControlError('The App is installed on more than one account. Enter the account to use.')
    chosen = matches[0]
    login, account_id, installation = chosen['account'].get('login'), chosen['account'].get('id'), chosen.get('id')
    if (not isinstance(login, str) or not applications.OWNER.fullmatch(login) or type(account_id) is not int
            or type(installation) is not int or installation <= 0 or chosen.get('repository_selection') not in ('all', 'selected')):
        raise ControlError('GitHub returned an unreadable installation')
    if chosen.get('suspended_at'):
        raise ControlError('The App’s installation is suspended on GitHub')
    token = mint(executor, installation, bearer)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM github_app WHERE id=1').fetchone():
            raise ControlError('GitHub is already connected')
        db.execute('INSERT INTO github_app (id, app_id, installation, account, account_id, selection, permissions, secret, actor, '
                   'created) VALUES (1,?,?,?,?,?,?,?,?,?)',
                   (int(app_id), installation, login, account_id, chosen['repository_selection'], json.dumps(granted),
                    applications.seal(executor, *SEAL, key), actor, now()))
        audit(executor, db, actor, login, 'connected', f'App {app_id}, installation {installation}, '
              + ('all repositories' if chosen['repository_selection'] == 'all' else 'selected repositories'))
    executor.github_token = ((int(app_id), installation), token, time.monotonic() + TOKEN_LIFETIME)
    try:
        sync(executor, actor)
    except ControlError:
        pass  # Recorded on the connection; Settings shows it and Refresh now retries.
    return {'account': login}


def disconnect(executor, actor, request):
    if str(request.get('confirmation', '')).strip() != 'DISCONNECT GitHub':
        raise ControlError('Type DISCONNECT GitHub to disconnect')
    with executor.store.connection(write=True) as db:
        row = db.execute('SELECT account FROM github_app WHERE id=1').fetchone()
        if not row:
            raise ControlError('GitHub is not connected')
        db.execute('DELETE FROM github_app')
        db.execute('DELETE FROM github_repositories')
        db.execute('DELETE FROM github_drafts')
        audit(executor, db, actor, row[0], 'disconnected', 'Sealed App key deleted. Approvals kept.')
    executor.github_token = None
    return {}


# Listing repositories --------------------------------------------------------------------------------------------

def stamp(value):
    try:
        return int(datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp())
    except ValueError:
        return 0


def entry_of(item):
    """A bounded, validated row for one repository GitHub listed, or None to skip it."""
    if not isinstance(item, dict):
        return None
    ident, name = item.get('id'), item.get('full_name')
    if type(ident) is not int or ident <= 0 or not isinstance(name, str) or name.count('/') != 1:
        return None
    owner, repo = name.split('/')
    if not applications.OWNER.fullmatch(owner) or not applications.REPO.fullmatch(repo) or repo in ('.', '..'):
        return None
    branch = item.get('default_branch')
    branch = branch if isinstance(branch, str) and applications.REF.fullmatch(branch) and '..' not in branch else ''
    return {'id': ident, 'name': name, 'private': item.get('private') is True, 'fork': item.get('fork') is True,
            'archived': item.get('archived') is True, 'branch': branch, 'pushed': stamp(item.get('pushed_at'))}


def blob_of(raw):
    return hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()


def branch_head(executor, token, repository, branch):
    data = api(executor, 'GET', f'/repos/{repository}/branches/{urllib.parse.quote(branch, safe="")}', token)
    sha = (data.get('commit') or {}).get('sha', '') if isinstance(data.get('commit'), dict) else ''
    if not repositories.SHA.fullmatch(str(sha)):
        raise ControlError('GitHub did not return a commit for that branch')
    return sha


def workflow_file(executor, token, repository, workflow, sha):
    return repositories.file_content(api(executor, 'GET', f'/repos/{repository}/contents/{workflow}', token, query={'ref': sha}))


def workflow_state(executor, token, repository, trusted):
    """Whether the approved workflow is still the exact file on the approved branch."""
    try:
        sha = branch_head(executor, token, repository, trusted['branch'])
        raw = workflow_file(executor, token, repository, trusted['workflow'], sha)
    except applications.ServiceError:
        return 'unknown'
    except ControlError:
        return 'missing'
    return 'current' if blob_of(raw) == trusted['blob'] else 'changed'


def sync(executor, actor='controller'):
    """List the installation's repositories, mark the ones it no longer lists, and recheck approved workflows."""
    if not connection(executor):
        raise ControlError('Connect GitHub in Settings first')
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE github_app SET attempted=? WHERE id=1', (now(),))
    try:
        token = installation_token(executor)
        found, total = {}, 0
        for page in range(1, PAGES + 1):
            result = api(executor, 'GET', '/installation/repositories', token, query={'per_page': PER_PAGE, 'page': page})
            items, total = result.get('repositories'), result.get('total_count', 0)
            if not isinstance(items, list):
                raise ControlError('GitHub returned an unreadable repository list')
            for entry in filter(None, map(entry_of, items)):
                found[entry['id']] = entry
            if len(items) < PER_PAGE:
                break
    except ControlError as error:
        with executor.store.connection(write=True) as db:
            db.execute('UPDATE github_app SET detail=? WHERE id=1', (str(error)[:200],))
        raise
    detail = (f'Showing the first {PAGES * PER_PAGE} of {total} repositories'
              if type(total) is int and total > PAGES * PER_PAGE else '')
    added = []
    with executor.store.connection(write=True) as db:
        known = {row[0] for row in db.execute('SELECT id FROM github_repositories')}
        db.execute('UPDATE github_repositories SET present=0')
        for entry in found.values():
            db.execute('INSERT INTO github_repositories (id, name, private, fork, archived, branch, pushed, present, seen) '
                       'VALUES (?,?,?,?,?,?,?,1,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, private=excluded.private, '
                       'fork=excluded.fork, archived=excluded.archived, branch=excluded.branch, pushed=excluded.pushed, present=1, '
                       'seen=excluded.seen',
                       (entry['id'], entry['name'], entry['private'], entry['fork'], entry['archived'], entry['branch'],
                        entry['pushed'], now()))
            if entry['id'] not in known:
                added.append(entry['name'])
        if known:  # The first listing after connecting is not news.
            for name in added[:20]:
                audit(executor, db, 'controller', name, 'repository listed', 'New in the GitHub installation. Not approved.')
        approvals = [dict(row) for row in db.execute(
            'SELECT a.repository, a.policy FROM repository_approvals a JOIN github_repositories r ON r.id=a.repository_id '
            'WHERE r.present=1')]
    states = {item['repository']: workflow_state(executor, token, item['repository'], json.loads(item['policy']))
              for item in approvals}
    with executor.store.connection(write=True) as db:
        for repository, state in states.items():
            db.execute('UPDATE repository_approvals SET workflow_state=?, checked=? WHERE repository=?', (state, now(), repository))
        db.execute('UPDATE github_app SET synced=?, detail=? WHERE id=1', (now(), detail))
        if actor != 'controller':
            audit(executor, db, actor, connection_account(db), 'refreshed', f'{len(found)} repositories, {len(added)} new')
    return {'repositories': len(found), 'new': len(added)}


def connection_account(db):
    row = db.execute('SELECT account FROM github_app WHERE id=1').fetchone()
    return row[0] if row else 'github'


def refresh(executor, actor, request):
    return sync(executor, actor)


def tick(executor):
    """Every SYNC_EVERY seconds from the controller tick. Failures are recorded, never raised into other tick tasks."""
    row = connection(executor)
    if not row or max(row['synced'], row['attempted']) + SYNC_EVERY > now():
        return
    try:
        sync(executor)
    except (ControlError, OSError, ValueError):
        pass


# Approving a repository --------------------------------------------------------------------------------------------

def listed(executor, ident):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM github_repositories WHERE id=?', (ident,)).fetchone()
    if not row:
        raise ControlError('Repository not found')
    return dict(row)


def approvable(executor, repo):
    if not repo['present']:
        raise ControlError('The GitHub installation no longer lists this repository')
    if repo['fork'] or repo['archived']:
        raise ControlError('Forks and archived repositories cannot be approved')
    if repositories.administered(repo['name']) is not None:
        raise ControlError('An administrator set this repository’s policy in the controller environment. Change it there.')


def ident_of(request, key='repository'):
    value = applications.text(request, key, 20, True)
    if not value.isdigit() or not 0 < int(value) < 2 ** 63:
        raise ControlError('Repository not found')
    return int(value)


def job_names(text):
    """The `name:` of each job in a workflow, read without a YAML parser: suggestions only, checked again at review."""
    names, inside = [], False
    for line in text.splitlines():
        if re.fullmatch(r'jobs:\s*(#.*)?', line):
            inside = True
        elif inside and line[:1] not in ('', ' ', '#'):
            inside = False
        elif inside:
            match = re.fullmatch(r' {4}name:\s*(["\']?)(.+?)\1\s*', line)
            if match and JOB.fullmatch(match.group(2)) and '${{' not in match.group(2):
                names.append(match.group(2))
    return names[:20]


def inspect(executor, actor, request):
    """Read the branch head and its release workflow into a 15-minute draft the operator reviews before approving."""
    repo = listed(executor, ident_of(request))
    approvable(executor, repo)
    branch = applications.text(request, 'branch', 100, True)
    workflow = applications.text(request, 'workflow', 200)
    if not applications.REF.fullmatch(branch) or '..' in branch:
        raise ControlError('Enter the release branch, for example main')
    if workflow and not repositories.WORKFLOW.fullmatch(workflow):
        raise ControlError('Choose a workflow file in .github/workflows')
    token = installation_token(executor)
    name = repo['name']
    sha = branch_head(executor, token, name, branch)
    draft = {'repository_id': repo['id'], 'repository': name.lower(), 'name': name, 'branch': branch, 'commit': sha}
    if not workflow:
        try:
            listing = api(executor, 'GET', f'/repos/{name}/contents/.github/workflows', token, query={'ref': sha}, kind=list)
        except applications.ServiceError:
            raise  # GitHub unreachable or failing: say so, not that the folder is missing.
        except ControlError:
            raise ControlError(f'{branch} has no .github/workflows folder. Add a release workflow first.') from None
        files = sorted(item['path'] for item in listing if isinstance(item, dict) and item.get('type') == 'file'
                       and isinstance(item.get('path'), str) and repositories.WORKFLOW.fullmatch(item['path']))[:MAX_WORKFLOWS]
        if not files:
            raise ControlError(f'{branch} has no workflow files. Add a release workflow first.')
        draft['workflows'] = files
    else:
        raw = workflow_file(executor, token, name, workflow, sha)
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            raise ControlError('The workflow file is not UTF-8 text') from None
        draft.update(workflow=workflow, blob=blob_of(raw), text=text, jobs=job_names(text))
    ident = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        db.execute('DELETE FROM github_drafts WHERE expires<?', (now(),))
        db.execute('INSERT INTO github_drafts (id, actor, expires, draft) VALUES (?,?,?,?)',
                   (ident, actor, now() + DRAFT_LIFETIME, json.dumps(draft)))
    return {'draft': ident}


def load_draft(executor, actor, ident):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM github_drafts WHERE id=?', (ident,)).fetchone()
    if not row or row['actor'] != actor or row['expires'] < now():
        raise ControlError('Approval draft not found. It lasts 15 minutes; start again from the repository.')
    return json.loads(row['draft'])


def default_image(repository):
    prefixes = image_prefixes()
    owner, repo = repository.lower().split('/')
    chosen = next((item for item in prefixes if item.endswith(f'/{owner}/')), prefixes[0] if prefixes else '')
    return chosen + repo if chosen else ''


def draft_view(executor, actor, operator, request):
    if not operator:
        raise ControlError('Approval draft not found')
    ident = applications.text(request, 'draft', 16, True)
    draft = load_draft(executor, actor, ident)
    current = {}
    with executor.store.connection() as db:
        row = db.execute('SELECT policy FROM repository_approvals WHERE repository_id=?', (draft['repository_id'],)).fetchone()
    if row:
        current = json.loads(row[0])
    return {**draft, 'draft': ident, 'runners': runners_for(draft['repository']), 'prefixes': image_prefixes(),
            'image': current.get('image') or default_image(draft['repository']), 'current': current,
            'frameworks': [(key, value['label']) for key, value in repositories.FRAMEWORKS.items()]}


def approve(executor, actor, request):
    ident = applications.text(request, 'draft', 16, True)
    draft = load_draft(executor, actor, ident)
    if not draft.get('workflow'):
        raise ControlError('Choose the release workflow first')
    repo = listed(executor, draft['repository_id'])
    approvable(executor, repo)
    repository = repo['name'].lower()
    if repository != draft['repository']:
        raise ControlError('The repository was renamed on GitHub. Start again from the repository.')
    framework = applications.text(request, 'framework', 20, True)
    job = applications.text(request, 'job', 100, True)
    runner, _, label = applications.text(request, 'runner', 201, True).partition('/')
    image = applications.text(request, 'image', 200, True)
    if framework not in repositories.FRAMEWORKS:
        raise ControlError('Choose Next.js or static Vite')
    if not JOB.fullmatch(job):
        raise ControlError('Enter the build job’s name exactly as the workflow names it')
    if not runner_allowed(repository, runner, label):
        raise ControlError('Choose a runner from the administrator’s list')
    if not image_allowed(image):
        raise ControlError('The image must be lowercase, without a tag or digest, under an allowed prefix: '
                           + (', '.join(image_prefixes()) or 'none are set'))
    if str(request.get('confirmation', '')).strip() != f'APPROVE {repository}':
        raise ControlError(f'Type APPROVE {repository} to approve')
    trusted = repositories.validate({'repository_id': repo['id'], 'branch': draft['branch'], 'workflow': draft['workflow'],
                                     'blob': draft['blob'], 'job': job, 'runner': runner, 'label': label, 'image': image,
                                     'framework': framework})
    with executor.store.connection(write=True) as db:
        if not db.execute('DELETE FROM github_drafts WHERE id=? AND actor=? AND expires>=?', (ident, actor, now())).rowcount:
            raise ControlError('Approval draft not found. Start again from the repository.')
        again = db.execute('SELECT 1 FROM repository_approvals WHERE repository=? OR repository_id=?',
                           (repository, repo['id'])).fetchone() is not None
        db.execute('DELETE FROM repository_approvals WHERE repository=? OR repository_id=?', (repository, repo['id']))
        db.execute('INSERT INTO repository_approvals (repository, repository_id, policy, revision, workflow_state, checked, actor, '
                   'created) VALUES (?,?,?,?,?,?,?,?)',
                   (repository, repo['id'], json.dumps(trusted, sort_keys=True), draft['commit'], 'current', now(), actor, now()))
        audit(executor, db, actor, repository, 'approved again' if again else 'approved',
              f'{draft["workflow"]} blob {draft["blob"][:12]} at {draft["commit"][:12]} on {draft["branch"]}, job "{job}", '
              f'runner {runner} ({label}), image {image}')
    return {'repository_id': repo['id']}


def revoke(executor, actor, request):
    ident = ident_of(request)
    with executor.store.connection(write=True) as db:
        row = db.execute('SELECT repository FROM repository_approvals WHERE repository_id=?', (ident,)).fetchone()
        if not row:
            raise ControlError('This repository is not approved in the dashboard')
        if str(request.get('confirmation', '')).strip() != f'REVOKE {row[0]}':
            raise ControlError(f'Type REVOKE {row[0]} to revoke')
        db.execute('DELETE FROM repository_approvals WHERE repository_id=?', (ident,))
        audit(executor, db, actor, row[0], 'approval revoked', 'Running applications keep running. New reviews are refused.')
    return {'repository_id': ident}


# Views ----------------------------------------------------------------------------------------------------------

def state_of(repo, approval):
    if repositories.administered(repo['name']) is not None:
        return 'administrator'
    if approval:
        return approval['workflow_state'] if repo.get('present', 1) else 'removed'
    if not repo.get('present', 1):
        return 'removed'
    if repo.get('archived'):
        return 'archived'
    if repo.get('fork'):
        return 'fork'
    return 'listed'


def public_connection(row, operator):
    """The connection without its sealed key; viewers do not see who connected it."""
    if not row:
        return None
    return {**{key: row[key] for key in ('app_id', 'installation', 'account', 'selection', 'synced', 'attempted', 'detail',
                                         'created')},
            'actor': row['actor'] if operator else '', 'permissions': json.loads(row['permissions'])}


def github_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        repos = [dict(row) for row in db.execute('SELECT * FROM github_repositories ORDER BY present DESC, pushed DESC, name')]
        approvals = {row['repository_id']: dict(row) for row in db.execute('SELECT * FROM repository_approvals')}
    listed_ids = {repo['id'] for repo in repos}
    rows = [{**repo, 'state': state_of(repo, approvals.get(repo['id']))} for repo in repos]
    for ident, approval in approvals.items():
        if ident not in listed_ids:
            rows.append({'id': ident, 'name': approval['repository'], 'private': True, 'fork': False, 'archived': False,
                         'branch': json.loads(approval['policy'])['branch'], 'pushed': 0, 'present': 0, 'state': 'removed'})
    return {'connection': public_connection(connection(executor), operator), 'repositories': rows,
            'runners': runners(), 'prefixes': image_prefixes(), 'every': SYNC_EVERY}


def repository_view(executor, actor, operator, request):
    ident = ident_of(request)
    with executor.store.connection() as db:
        repo = db.execute('SELECT * FROM github_repositories WHERE id=?', (ident,)).fetchone()
        approval = db.execute('SELECT * FROM repository_approvals WHERE repository_id=?', (ident,)).fetchone()
    if not repo and not approval:
        raise ControlError('Repository not found')
    approval = dict(approval) if approval else None
    repo = dict(repo) if repo else {'id': ident, 'name': approval['repository'], 'private': True, 'fork': 0, 'archived': 0,
                                    'branch': '', 'pushed': 0, 'present': 0}
    trusted = json.loads(approval['policy']) if approval else None
    administered = repositories.administered(repo['name'])
    if administered is not None:
        try:
            trusted = repositories.validate(administered)
        except ControlError:
            trusted = None
    if approval and not operator:
        approval['actor'] = ''
    staging = [item['host'] for item in executor.fleet.servers()
               if item['environment'] in ('staging', 'development', 'isolated')
               and executor.fleet.capabilities(item['host']).get('repository_stage')]
    checks = []
    if trusted:
        checks = [('GitHub App connected', connection(executor) is not None),
                  ('Release workflow unchanged since approval', administered is not None or approval['workflow_state'] == 'current'),
                  ('Runner on the administrator’s list',
                   administered is not None or runner_allowed(repo['name'], trusted['runner'], trusted['label'])),
                  ('Image under an allowed prefix', administered is not None or image_allowed(trusted['image'])),
                  ('A staging server with repository staging enabled', bool(staging))]
    return {'repository': repo, 'state': state_of(repo, approval), 'approval': approval, 'trusted': trusted,
            'administered': administered is not None, 'checks': checks, 'connected': connection(executor) is not None,
            'runners': runners_for(repo['name']), 'prefixes': image_prefixes()}


def install(executor, state_dir):
    executor.views.update(github=github_view, github_repository=repository_view, github_draft=draft_view)
    executor.operator_routes.update({'github-connect': connect, 'github-disconnect': disconnect, 'github-refresh': refresh,
                                     'github-inspect': inspect, 'github-approve': approve, 'github-revoke': revoke})
    executor.ticks.append(tick)
