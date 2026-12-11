"""Connect GitHub: a private, read-only GitHub App lists the owner's repositories; operators approve which may deploy.

The owner creates the App with one click: Deploy sends GitHub an App manifest (read-only metadata, contents and
Actions, no webhook), GitHub sends the browser back with a one-time code, and Deploy exchanges it for the App's ID and
private key, so nobody copies a key file. The owner then installs the App, and GitHub sends the browser back again.
Pasting the ID and key of an App made by hand still works. Deploy seals the key like the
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
import hmac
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
import release_kit
import repositories
from control import ControlError

APP_ID = re.compile(r'[1-9][0-9]{0,11}')
TOKEN = applications.GITHUB_TOKEN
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
AI_SEAL = ('anthropic', 'scan')
AI_KEY = re.compile(r'sk-ant-[A-Za-z0-9_-]{20,300}')
SCAN_PER_SYNC = 5
# One-click setup (GitHub's App manifest flow). GitHub's conversion code lasts an hour; so do Deploy's states.
MANIFEST_LIFETIME = 3600
# A created App waits this long to be installed: its key is sealed like a connected one, and starting over would
# leave an orphan App on GitHub.
PENDING_LIFETIME = 7 * 86400
APP_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._()-]{1,33}')
CODE = re.compile(r'[A-Za-z0-9_-]{8,200}')
SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,99}')
ORIGIN = re.compile(r'https://[a-z0-9.-]{1,253}(?::[0-9]{1,5})?')
STATE = re.compile(r'[A-Za-z0-9_-]{20,100}')
STARTED, PENDING = 'github.manifest', 'github.pending'
PENDING_SEAL = ('github-app', 'pending')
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
    return attach(executor, actor, app_id, key, account)


def attach(executor, actor, app_id, key, account='', installation=None):
    """Check the App and its installation on GitHub, seal the key and list the repositories.

    installation, when GitHub named it in the setup redirect, must be one of this App's installations."""
    if connection(executor):
        raise ControlError('GitHub is already connected. Disconnect it before connecting another App.')
    bearer = app_jwt(app_id, key)
    app = api(executor, 'GET', '/app', bearer)
    if app.get('id') != int(app_id):
        raise ControlError('This key belongs to a different GitHub App')
    granted = checked_permissions(app.get('permissions'))
    found = api(executor, 'GET', '/app/installations', bearer, query={'per_page': 100}, kind=list)
    matches = [item for item in found if isinstance(item, dict) and isinstance(item.get('account'), dict)
               and (not account or str(item['account'].get('login', '')).lower() == account)
               and (installation is None or item.get('id') == installation)]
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


# One-click setup -------------------------------------------------------------------------------------------------

def digest(state):
    return hashlib.sha256(state.encode()).hexdigest()


def saved(db, key):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else None


def store(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)', (key, json.dumps(value)))


def fresh(entry, lifetime=MANIFEST_LIFETIME):
    return bool(entry) and now() - int(entry.get('created', 0)) < lifetime


def claim(db, key, state, actor=None):
    """Use a saved state once: it must match, be fresh and, when actor is given, belong to that operator."""
    entry = saved(db, key)
    ok = (isinstance(state, str) and STATE.fullmatch(state) and fresh(entry, PENDING_LIFETIME if key == PENDING else MANIFEST_LIFETIME)
          and hmac.compare_digest(entry.get('state', ''), digest(state)) and (actor is None or entry.get('actor') == actor))
    return entry if ok else None


def manifest(origin, name):
    return {'name': name, 'url': origin, 'description': 'Lets Vlyntro Deploy list your repositories and read their release '
            'workflows and builds. Read-only.', 'public': False,
            'hook_attributes': {'url': origin + '/', 'active': False}, 'redirect_url': origin + '/github/created',
            'setup_url': origin + '/github/installed', 'setup_on_update': False, 'request_oauth_on_install': False,
            'default_permissions': dict(PERMISSIONS), 'default_events': []}


def manifest_start(executor, actor, request):
    """The App manifest and the GitHub address the operator's browser posts it to. Nothing is created yet."""
    origin = applications.text(request, 'origin', 300, True).rstrip('/')
    name = applications.text(request, 'name', 34).strip() or 'Vlyntro Deploy'
    if not ORIGIN.fullmatch(origin):
        raise ControlError('The dashboard’s public address is not configured')
    if not APP_NAME.fullmatch(name):
        raise ControlError('Use 2 to 34 letters, digits, spaces, dots, dashes or brackets for the App name')
    if connection(executor):
        raise ControlError('GitHub is already connected. Disconnect it before connecting another App.')
    state = secrets.token_urlsafe(32)
    with executor.store.connection(write=True) as db:
        if fresh(saved(db, PENDING), PENDING_LIFETIME):
            raise ControlError('An App was already created on GitHub. Install it, or start over below.')
        store(db, STARTED, {'state': digest(state), 'actor': actor, 'created': now()})
    return {'url': 'https://github.com/settings/apps/new?state=' + state, 'manifest': json.dumps(manifest(origin, name)),
            'name': name}


def manifest_created(executor, actor, request):
    """GitHub sent the browser back with a one-time code: exchange it for the App's ID and private key."""
    code, state = str(request.get('code', '')), str(request.get('state', ''))
    with executor.store.connection(write=True) as db:
        started = claim(db, STARTED, state, actor)
        db.execute('DELETE FROM settings WHERE key=?', (STARTED,))
    if not started:
        raise ControlError('This GitHub sign-up link has expired or was started by someone else. Start again in Settings.')
    if not CODE.fullmatch(code):
        raise ControlError('GitHub did not send a usable code. Start again in Settings.')
    app = api(executor, 'POST', f'/app-manifests/{code}/conversions', '', ok=(201,))
    app_id, slug, owner = app.get('id'), app.get('slug'), app.get('owner')
    login = owner.get('login') if isinstance(owner, dict) else None
    if (type(app_id) is not int or not APP_ID.fullmatch(str(app_id)) or not isinstance(slug, str) or not SLUG.fullmatch(slug)
            or not isinstance(login, str) or not applications.OWNER.fullmatch(login)):
        raise ControlError('GitHub returned an unreadable App')
    checked_permissions(app.get('permissions'))
    key = private_key(app.get('pem'))
    # The client secret and webhook secret GitHub also returns are not needed and are never stored.
    install_state = secrets.token_urlsafe(32)
    name = str(app.get('name') or slug)[:100]
    with executor.store.connection(write=True) as db:
        store(db, PENDING, {'app_id': app_id, 'slug': slug, 'name': name, 'account': login, 'actor': actor, 'created': now(),
                            'state': digest(install_state), 'secret': applications.seal(executor, *PENDING_SEAL, key)})
        audit(executor, db, actor, login, 'app created', f'App {app_id} ({slug}) created on GitHub; waiting for its installation')
    return {'url': f'https://github.com/apps/{slug}/installations/new?state={install_state}', 'slug': slug}


def finish(executor, actor, state=None, installation=None):
    with executor.store.connection() as db:
        pending = claim(db, PENDING, state) if state is not None else saved(db, PENDING)
    if not pending or not fresh(pending, PENDING_LIFETIME):
        raise ControlError('This GitHub installation link has expired. Start again in Settings.' if state is not None
                           else 'There is no App waiting to be connected')
    key = applications.unseal(executor, *PENDING_SEAL, pending['secret'])
    result = attach(executor, actor, str(pending['app_id']), key, pending['account'].lower(), installation)
    with executor.store.connection(write=True) as db:
        db.execute('DELETE FROM settings WHERE key IN (?,?)', (PENDING, STARTED))
    return result


def manifest_installed(executor, actor, request):
    """GitHub sent the browser back after the installation."""
    raw = str(request.get('installation', ''))
    if not raw.isdigit() or not 0 < len(raw) <= 12:
        raise ControlError('GitHub did not name the installation. Select Finish connecting in Settings.')
    return finish(executor, actor, str(request.get('state', '')), int(raw))


def manifest_finish(executor, actor, request):
    """For when GitHub's setup redirect did not arrive: connect the waiting App to its installation."""
    return finish(executor, actor)


def manifest_cancel(executor, actor, request):
    with executor.store.connection(write=True) as db:
        pending = saved(db, PENDING)
        db.execute('DELETE FROM settings WHERE key IN (?,?)', (PENDING, STARTED))
        if pending:
            audit(executor, db, actor, pending.get('account', ''), 'app discarded',
                  f'Sealed key of App {pending.get("app_id")} deleted. Delete the App on GitHub too.')
    return {}


def public_pending(executor, operator):
    with executor.store.connection() as db:
        pending = saved(db, PENDING)
    if not pending or not fresh(pending, PENDING_LIFETIME):
        return None
    return {'name': pending['name'], 'slug': pending['slug'], 'account': pending['account'], 'created': pending['created'],
            'actor': pending['actor'] if operator else ''}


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
        due = [dict(row) for row in db.execute(
            'SELECT * FROM github_repositories WHERE present=1 AND fork=0 AND archived=0 AND branch<>\'\' '
            'AND (scanned=0 OR pushed>scanned) ORDER BY pushed DESC, id LIMIT ?', (SCAN_PER_SYNC,))]
    for repo in due:
        try:
            scan(executor, token, repo)
        except applications.ServiceError:
            break  # GitHub is failing: the next listing tries again.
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


# Working out how a repository builds -----------------------------------------------------------------------------

def runner_labels(repository):
    """Labels a generated workflow may name: the administrator's runners for this repository, else the runner the
    Mac Studio provisioner would create for it."""
    scoped = [item['label'] for item in runners_for(repository) if item['repositories'] is not None]
    return scoped or [release_kit.runner_name(repository)]


def read_repository(executor, token, repo):
    """The default branch head, its top-level names, the fixed files' text and the release workflow, all bounded."""
    name = repo['name']
    if not repo['branch']:
        raise ControlError('The repository has no default branch yet')
    sha = branch_head(executor, token, name, repo['branch'])
    listing = api(executor, 'GET', f'/repos/{name}/contents/', token, query={'ref': sha}, kind=list)
    entries = {item['name']: item for item in listing[:release_kit.MAX_NAMES]
               if isinstance(item, dict) and isinstance(item.get('name'), str) and 0 < len(item['name']) <= 255}
    texts, total = {}, 0
    for filename in release_kit.READ:
        item = entries.get(filename)
        if not item or item.get('type') != 'file' or not isinstance(item.get('size'), int):
            continue
        if item['size'] > release_kit.MAX_FILE or total + item['size'] > release_kit.MAX_TOTAL:
            texts[filename] = None
            continue
        try:
            texts[filename] = release_kit.bounded(workflow_file(executor, token, name, filename, sha))
        except applications.ServiceError:
            raise
        except ControlError:
            texts[filename] = None
        total += item['size']
    release = None
    if '.github' in entries:
        try:
            release = release_kit.bounded(workflow_file(executor, token, name, release_kit.WORKFLOW_PATH, sha))
        except applications.ServiceError:
            raise
        except ControlError:
            release = None
    return sha, sorted(entries), texts, release


def last_run(executor, token, repo):
    result = api(executor, 'GET', f'/repos/{repo["name"]}/actions/workflows/vlyntro-release.yml/runs', token,
                 query={'branch': repo['branch'], 'per_page': 1})
    runs = result.get('workflow_runs')
    run = runs[0] if isinstance(runs, list) and runs and isinstance(runs[0], dict) else None
    if not run:
        return None
    sha = run.get('head_sha')
    return {'status': run.get('status') if run.get('status') in ('queued', 'in_progress', 'completed', 'waiting', 'pending') else 'unknown',
            'conclusion': run.get('conclusion') if isinstance(run.get('conclusion'), str) and len(run['conclusion']) < 30 else '',
            'commit': sha if isinstance(sha, str) and repositories.SHA.fullmatch(sha) else '',
            'created': stamp(run.get('created_at'))}


def scan(executor, token, repo):
    """Detection without AI. GitHub failures propagate; anything else is stored as the scan's error."""
    try:
        sha, names, texts, release = read_repository(executor, token, repo)
        labels = list(dict.fromkeys(runner_labels(repo['name']) + [item['label'] for item in runners_for(repo['name'])]))
        found = (release_kit.match(release, repo['name'], repo['branch'], labels, default_image(repo['name']))
                 if release is not None else None)
        result = {**release_kit.detect(names, texts, release, found), 'commit': sha,
                  'template': {'framework': found[0], 'label': found[1]} if found else None, 'run': None}
        if release is not None:
            try:
                result['run'] = last_run(executor, token, repo)
            except applications.ServiceError:
                raise
            except ControlError:
                result['run'] = None
    except applications.ServiceError:
        raise
    except ControlError as error:
        result = {'error': str(error)[:200]}
    with executor.store.connection(write=True) as db:
        row = db.execute('SELECT scan FROM github_repositories WHERE id=?', (repo['id'],)).fetchone()
        previous = json.loads(row[0]) if row else {}
        if previous.get('ai'):
            result['ai'] = previous['ai']
        db.execute('UPDATE github_repositories SET scan=?, scanned=? WHERE id=?', (json.dumps(result), now(), repo['id']))
    return result


def scan_now(executor, actor, request):
    repo = listed(executor, ident_of(request))
    if not repo['present']:
        raise ControlError('The GitHub installation no longer lists this repository')
    scan(executor, installation_token(executor), repo)
    return {'repository_id': repo['id']}


def ai_key(executor):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM github_ai WHERE id=1').fetchone()
    return dict(row) if row else None


def save_ai_key(executor, actor, request):
    key = str(request.get('api_key', '')).strip()
    if not AI_KEY.fullmatch(key):
        raise ControlError('Paste an Anthropic API key. It starts with sk-ant-')
    with executor.store.connection(write=True) as db:
        again = db.execute('SELECT 1 FROM github_ai WHERE id=1').fetchone() is not None
        db.execute('INSERT INTO github_ai (id, secret, actor, created) VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                   'secret=excluded.secret, actor=excluded.actor, created=excluded.created',
                   (applications.seal(executor, *AI_SEAL, key), actor, now()))
        audit(executor, db, actor, 'anthropic', 'AI key replaced' if again else 'AI key saved',
              'Sealed. Used only when an operator asks for a suggestion.')
    return {}


def remove_ai_key(executor, actor, request):
    if str(request.get('confirmation', '')).strip() != 'REMOVE AI key':
        raise ControlError('Type REMOVE AI key to remove it')
    with executor.store.connection(write=True) as db:
        if not db.execute('DELETE FROM github_ai WHERE id=1').rowcount:
            raise ControlError('No AI key is saved')
        audit(executor, db, actor, 'anthropic', 'AI key removed')
    return {}


def suggest(executor, actor, request):
    """Ask Claude Haiku 5.5 how a repository could build, when detection is unsure. Proposes only; stored and shown."""
    repo = listed(executor, ident_of(request))
    if not repo['present']:
        raise ControlError('The GitHub installation no longer lists this repository')
    saved = json.loads(repo['scan'] or '{}')
    if saved.get('sure') and not saved.get('error'):
        raise ControlError('Detection already recognised this repository. Check again if it changed.')
    row = ai_key(executor)
    if not row:
        raise ControlError('Add an Anthropic API key in Settings first')
    key = applications.unseal(executor, *AI_SEAL, row['secret'])
    sha, names, texts, _ = read_repository(executor, installation_token(executor), repo)
    sent = sorted(name for name, text in texts.items() if text is not None)
    prompt = f'Repository: {repo["name"]} (default branch {repo["branch"]})\n\n' + release_kit.scan_files(names, texts)
    text, used_in, used_out = release_kit.ask(key, release_kit.SYSTEM, prompt)
    result = {**release_kit.suggestion(text, repositories.ROOT), 'commit': sha, 'model': release_kit.MODEL,
              'input': int(used_in), 'output': int(used_out), 'cost': release_kit.cost(int(used_in), int(used_out)),
              'files': sent, 'actor': actor, 'at': now()}
    with executor.store.connection(write=True) as db:
        current = db.execute('SELECT scan FROM github_repositories WHERE id=?', (repo['id'],)).fetchone()
        scan_data = json.loads(current[0]) if current else {}
        scan_data['ai'] = result
        db.execute('UPDATE github_repositories SET scan=? WHERE id=?', (json.dumps(scan_data), repo['id']))
        audit(executor, db, actor, repo['name'].lower(), 'AI suggestion',
              f'{release_kit.MODEL} read {len(sent)} files at {sha[:12]}: {used_in} tokens in, {used_out} out, '
              f'about ${result["cost"]:.4f}. Proposal only.')
    return {'repository_id': repo['id']}


def workflow_view(executor, actor, operator, request):
    """The ready-to-commit workflow and files for one repository, and what the Mac Studio needs."""
    repo = listed(executor, ident_of(request))
    framework = applications.text(request, 'framework', 20)
    saved = json.loads(repo['scan'] or '{}')
    if framework not in release_kit.PORTS:
        framework = saved.get('framework') if saved.get('framework') in release_kit.PORTS else 'nextjs'
    scoped = [item for item in runners_for(repo['name']) if item['repositories'] is not None]
    label = scoped[0]['label'] if scoped else release_kit.runner_name(repo['name'])
    image = default_image(repo['name'])
    branch = repo['branch'] or 'main'
    provisioned = release_kit.runner_name(repo['name'])
    return {'repository': repo, 'framework': framework, 'branch': branch, 'label': label, 'listed': bool(scoped),
            'image': image, 'image_allowed': image_allowed(image), 'path': release_kit.WORKFLOW_PATH,
            'workflow': release_kit.workflow(repo['name'], branch, framework, label, image or 'ghcr.io/OWNER/REPOSITORY'),
            'files': release_kit.files(framework), 'instructions': release_kit.instructions(repo['name'], framework),
            'provision': f'./provision-repository.py apply {repo["name"]}',
            'runner_entry': json.dumps({'runner': provisioned, 'label': provisioned, 'repositories': [repo['name'].lower()]}),
            'frameworks': [(key, value['label']) for key, value in repositories.FRAMEWORKS.items()]}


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


def template_of(draft):
    """The builder a draft's workflow was generated for, when it is the unchanged template for a listed runner."""
    if not isinstance(draft.get('text'), str) or draft.get('workflow') != release_kit.WORKFLOW_PATH:
        return None
    choices = {item['label']: item['runner'] for item in runners_for(draft['repository'])}
    image = default_image(draft['repository'])
    if not choices or not image_allowed(image):
        return None
    found = release_kit.match(draft['text'], draft['name'], draft['branch'], list(choices), image)
    return {'framework': found[0], 'label': found[1], 'runner': choices[found[1]], 'image': image} if found else None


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
            'template': template_of(draft), 'job_name': release_kit.JOB,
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
    template = template_of(draft) if request.get('template') == '1' else None
    if request.get('template') == '1' and not template:
        raise ControlError('This workflow is not the unchanged Vlyntro template for a listed runner. Review it and type the '
                           'confirmation instead.')
    if template:
        framework, job, runner, label, image = (template['framework'], release_kit.JOB, template['runner'], template['label'],
                                                template['image'])
    else:
        framework = applications.text(request, 'framework', 20, True)
        job = applications.text(request, 'job', 100, True)
        runner, _, label = applications.text(request, 'runner', 201, True).partition('/')
        image = applications.text(request, 'image', 200, True)
    if framework not in repositories.FRAMEWORKS:
        raise ControlError('Choose Next.js, Node.js server or static Vite')
    if not JOB.fullmatch(job):
        raise ControlError('Enter the build job’s name exactly as the workflow names it')
    if not runner_allowed(repository, runner, label):
        raise ControlError('Choose a runner from the administrator’s list')
    if not image_allowed(image):
        raise ControlError('The image must be lowercase, without a tag or digest, under an allowed prefix: '
                           + (', '.join(image_prefixes()) or 'none are set'))
    if not template and str(request.get('confirmation', '')).strip() != f'APPROVE {repository}':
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
              f'runner {runner} ({label}), image {image}' + (', unchanged Vlyntro template' if template else ''))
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
    rows = [{**repo, 'state': state_of(repo, approvals.get(repo['id'])), 'scan': json.loads(repo['scan'] or '{}')} for repo in repos]
    for ident, approval in approvals.items():
        if ident not in listed_ids:
            rows.append({'id': ident, 'name': approval['repository'], 'private': True, 'fork': False, 'archived': False,
                         'branch': json.loads(approval['policy'])['branch'], 'pushed': 0, 'present': 0, 'state': 'removed',
                         'scan': {}})
    key = ai_key(executor)
    return {'connection': public_connection(connection(executor), operator), 'pending': public_pending(executor, operator),
            'repositories': rows,
            'runners': runners(), 'prefixes': image_prefixes(), 'every': SYNC_EVERY,
            'ai': {'created': key['created'], 'actor': key['actor'] if operator else ''} if key else None,
            'model': release_kit.MODEL}


def checklist(repo, scan_data, approval, trusted, administered, connected, staging):
    """Every step from "listed" to "deployable", with what to do next. ``needed`` marks the steps a deployment needs."""
    supported = bool(scan_data.get('supported'))
    workflow = scan_data.get('workflow')
    # GitHub runners on a personal account belong to one repository, so only a runner listed for this repository
    # counts. The generated workflow asks for exactly that runner.
    listed_runner = any(item['repositories'] is not None for item in runners_for(repo['name']))
    run = scan_data.get('run') or {}
    approved = administered or bool(approval and approval['workflow_state'] == 'current')
    steps = [
        ('GitHub App connected', connected, 'Connect GitHub in Settings.', True),
        ('A Next.js app, Node.js server or static Vite site', supported,
         scan_data.get('error') or ('Not checked yet.' if not scan_data else
                                    f'Detected {scan_data.get("label", "nothing Deploy recognises")}. See How it builds.'), False),
        (f'Release workflow {(trusted or {}).get("workflow") or release_kit.WORKFLOW_PATH}',
         administered or workflow in ('template', 'custom') or trusted is not None,
         'Commit the generated workflow. See Release workflow.', False),
        ('Mac Studio runner on the administrator’s list',
         administered or (trusted is not None and runner_allowed(repo['name'], trusted['runner'], trusted['label'])) or
         (trusted is None and listed_runner),
         'This repository needs its own Mac Studio builder, set up once. See Release workflow.', True),
        ('Approved for deployment', approved,
         'The workflow changed since approval. Review the new version.' if approval and not approved else
         'An operator approves the release workflow below.', True),
    ]
    if trusted is not None and not administered:
        steps.append(('Image under an allowed prefix', image_allowed(trusted['image']),
                      'Ask an administrator to allow the image prefix.', True))
    if workflow in ('template', 'custom') or trusted is not None:
        done = run.get('status') == 'completed' and run.get('conclusion') == 'success'
        steps.append(('Last release run succeeded', done,
                      'No release run yet. Push to the default branch.' if not run else
                      f'The last run is {run.get("conclusion") or run.get("status")}. Check it on GitHub.', False))
    steps.append(('A staging server with repository staging enabled', bool(staging),
                  'Enable repository staging on a staging server’s agent.', True))
    return [{'label': label, 'ok': bool(ok), 'hint': '' if ok else hint, 'needed': needed} for label, ok, hint, needed in steps]


def repository_view(executor, actor, operator, request):
    ident = ident_of(request)
    with executor.store.connection() as db:
        repo = db.execute('SELECT * FROM github_repositories WHERE id=?', (ident,)).fetchone()
        approval = db.execute('SELECT * FROM repository_approvals WHERE repository_id=?', (ident,)).fetchone()
    if not repo and not approval:
        raise ControlError('Repository not found')
    approval = dict(approval) if approval else None
    repo = dict(repo) if repo else {'id': ident, 'name': approval['repository'], 'private': True, 'fork': 0, 'archived': 0,
                                    'branch': '', 'pushed': 0, 'present': 0, 'scan': '{}', 'scanned': 0}
    scan_data = json.loads(repo.pop('scan', None) or '{}')
    trusted = json.loads(approval['policy']) if approval else None
    administered = repositories.administered(repo['name'])
    if administered is not None:
        try:
            trusted = repositories.validate(administered)
        except ControlError:
            trusted = None
    if approval and not operator:
        approval['actor'] = ''
    if scan_data.get('ai') and not operator:
        scan_data['ai'] = {**scan_data['ai'], 'actor': ''}
    staging = [item['host'] for item in executor.fleet.servers()
               if item['environment'] in ('staging', 'development', 'isolated')
               and executor.fleet.capabilities(item['host']).get('repository_stage')]
    connected = connection(executor) is not None
    checks = checklist(repo, scan_data, approval, trusted, administered is not None, connected, staging)
    return {'repository': repo, 'state': state_of(repo, approval), 'approval': approval, 'trusted': trusted,
            'administered': administered is not None, 'checks': checks, 'connected': connected,
            'ready': trusted is not None and all(item['ok'] for item in checks if item['needed']),
            'scan': scan_data, 'ai_ready': ai_key(executor) is not None, 'model': release_kit.MODEL,
            'runners': runners_for(repo['name']), 'prefixes': image_prefixes()}


def install(executor, state_dir):
    executor.views.update(github=github_view, github_repository=repository_view, github_draft=draft_view,
                          github_workflow=workflow_view)
    executor.operator_routes.update({'github-connect': connect, 'github-disconnect': disconnect, 'github-refresh': refresh,
                                     'github-inspect': inspect, 'github-approve': approve, 'github-revoke': revoke,
                                     'github-scan': scan_now, 'github-suggest': suggest, 'github-ai-key': save_ai_key,
                                     'github-ai-remove': remove_ai_key, 'github-manifest-start': manifest_start,
                                     'github-manifest-created': manifest_created, 'github-manifest-installed': manifest_installed,
                                     'github-manifest-finish': manifest_finish, 'github-manifest-cancel': manifest_cancel})
    executor.ticks.append(tick)
