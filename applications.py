"""Phase 5 stages 6 and 7: deploying and managing applications on the package path.

Every application is a packaged instance (see docs/phase-3/package-contract.md): CRMs, websites and custom
applications alike. GitHub repositories enter as packages their own CI built and published by digest; Deploy reads
the manifest and never builds on a server. A deployment is the existing ``provision`` job followed by a pipeline the
controller advances on its own: DNS (created through a connected Cloudflare zone, or checked until it points at the
server), HTTPS and health from the server itself, then backups. Production starts staged; going live stays a separate
approval, exactly as in the demo-to-production promotion.

Management reuses the same agent: ``configure`` for declared secrets (write-only), ``upgrade`` for updates and
rollbacks by digest (with a recovery point first), ``suspend``/``resume`` for archiving, and provisioning from a
recovery point for development clones on the same server.
"""
import base64
import ipaddress
import json
import os
import re
import secrets
import time
import urllib.parse

import appspec
import backups
import lifecycle
import package
import providers
import repositories
import vault
from control import ControlError

CATEGORIES = {'crm': 'CRM', 'website': 'Website', 'app': 'Custom application'}
ENVIRONMENTS = {'production': ('production', 'production'), 'demo': ('demo', 'demo'), 'development': ('development', 'demo')}
PREFIXES = {'demo': 'demo-', 'development': 'dev-'}
CATEGORY_PREFIX = {'crm': 'crm-', 'website': 'site-', 'app': 'app-'}
SIZES = {'small': 'Small', 'standard': 'Standard', 'large': 'Large'}
BACKUP_CHOICES = {'daily': 86400, 'six-hourly': 6 * 3600, 'off': 0}
OWNER = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')
REPO = re.compile(r'[A-Za-z0-9._-]{1,100}')
REF = re.compile(r'[A-Za-z0-9._/-]{1,100}')
PATH = re.compile(r'[A-Za-z0-9._/-]{1,200}\.json')
ZONE = re.compile(r'(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+')
SECRET_NAME = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
HEALTH_ATTEMPTS = 30
GITHUB = 'https://api.github.com'
# GitHub tokens: classic (ghp_…, 40 characters) and the longer installation tokens GitHub issues since late 2026
# (ghs_…, several hundred characters with dots and dashes). Nothing that could break an HTTP header.
GITHUB_TOKEN = re.compile(r'[A-Za-z0-9_.-]{20,2048}')
CLOUDFLARE = 'https://api.cloudflare.com/client/v4'
ACTIVE = ('provisioning', 'waiting for server', 'active', 'staged', 'suspended', 'archived')


class ServiceError(ControlError):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def now():
    return int(time.time())


text = lifecycle.text


def audit(executor, db, actor, server, project, action, event, detail=''):
    lifecycle.audit(executor, db, actor, server, project, action, event, detail)


def category(manifest):
    return manifest.get('category', 'crm')


# Sealed tokens for GitHub and Cloudflare: same treatment as provider tokens ------------------------------

def seal(executor, kind, key, token):
    blob = vault.seal_bytes(json.dumps({'token': token}).encode(), backups.recipients(executor), {kind: key})
    return base64.b64encode(blob).decode()


def unseal(executor, kind, key, blob):
    if not blob:
        return ''
    plain, _ = vault.open_bytes(base64.b64decode(blob), executor.fleet.identity.box, context={kind: key})
    return json.loads(plain)['token']


def transport(executor, service):
    factory = getattr(executor, 'service_transport', None)
    return factory(service) if factory else providers.HttpTransport()


def call(executor, service, base, method, path, token, body=None, query=None, ok=(200,)):
    url = base + path + ('?' + urllib.parse.urlencode(query) if query else '')
    try:
        status, payload = transport(executor, service)(method, url, token, body)
    except (OSError, ValueError) as error:
        if method != 'GET':
            raise ServiceError(f'No answer from {service} after the request was sent. Check it there before trying again.', True) from error
        raise ServiceError(f'{service} could not be reached', True) from error
    if status not in ok:
        if status in (401, 403):
            raise ControlError(f'{service} refused the token')
        if status == 404:
            raise ControlError(f'{service} has no such resource, or the token cannot see it')
        raise ServiceError(f'{service} refused the request ({status})', status == 429 or 500 <= status < 600)
    return payload


# GitHub: packages published by a repository's own CI ----------------------------------------------------

def github_manifest(executor, row, token):
    """The commit a ref points to and the package manifest file at exactly that commit."""
    base = f'/repos/{row["owner"]}/{row["repo"]}'
    commit = call(executor, 'GitHub', GITHUB, 'GET', f'{base}/commits/{urllib.parse.quote(row["ref"], safe="/")}', token)
    sha = commit.get('sha', '') if isinstance(commit, dict) else ''
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ControlError('GitHub did not return a commit for that branch or tag')
    content = call(executor, 'GitHub', GITHUB, 'GET', f'{base}/contents/{urllib.parse.quote(row["path"], safe="/")}', token,
                   query={'ref': sha})
    if not isinstance(content, dict) or content.get('type') != 'file' or content.get('encoding') != 'base64':
        raise ControlError(f'{row["path"]} is not a file in that commit')
    try:
        raw = base64.b64decode(content.get('content', ''), validate=False)
        if len(raw) > 128 * 1024:
            raise ControlError('The package manifest is larger than 128 KiB')
        manifest = package.validate(json.loads(raw))
    except ValueError as error:
        raise ControlError(f'{row["path"]} is not a valid package manifest: {error}') from error
    source = manifest.get('source') or {}
    if str(source.get('repository', '')).lower() != f'{row["owner"]}/{row["repo"]}'.lower():
        raise ControlError('The manifest names a different source repository. Deploy only accepts packages built by '
                           'the repository they come from.')
    return sha, manifest


def register(executor, actor, manifest):
    """Register a manifest version unless that exact version is already registered."""
    existing = None
    with executor.store.connection() as db:
        existing = db.execute('SELECT digest FROM templates WHERE name=? AND version=?', (manifest['name'], manifest['version'])).fetchone()
    if existing:
        if existing[0] != package.digest(manifest):
            raise ControlError(f'{manifest["name"]} {manifest["version"]} is already registered with different contents. '
                               'Publish a new version.')
        return False
    lifecycle.register_template(executor, actor, {'manifest': json.dumps(manifest)})
    return True


def connect_source(executor, actor, request):
    owner, repo = text(request, 'owner', 39, True), text(request, 'repo', 100, True)
    ref, path = text(request, 'ref', 100) or 'main', text(request, 'path', 200) or 'vlyntro-package.json'
    if not OWNER.fullmatch(owner) or not REPO.fullmatch(repo) or repo in ('.', '..'):
        raise ControlError('Enter the repository as owner and name, for example kingnazz and vlyntro-crm')
    if not REF.fullmatch(ref) or '..' in ref or not PATH.fullmatch(path) or '..' in path:
        raise ControlError('Use a branch or tag name and a .json path inside the repository')
    token = request.get('token') if isinstance(request.get('token'), str) else ''
    token = token.strip()
    if token and not GITHUB_TOKEN.fullmatch(token):
        raise ControlError('Paste the GitHub token exactly as GitHub shows it, or leave it empty for a public repository')
    row = {'owner': owner, 'repo': repo, 'ref': ref, 'path': path}
    sha, manifest = github_manifest(executor, row, token)
    source_id = secrets.token_hex(8)
    added = register(executor, actor, manifest)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM package_sources WHERE owner=? AND repo=? AND path=?', (owner, repo, path)).fetchone():
            raise ControlError('This repository is already connected')
        db.execute("INSERT INTO package_sources (id, owner, repo, ref, path, secret, status, revision, name, version, checked, "
                   "detail, actor, created) VALUES (?,?,?,?,?,?,'connected',?,?,?,?,?,?,?)",
                   (source_id, owner, repo, ref, path, seal(executor, 'github', source_id, token) if token else '', sha,
                    manifest['name'], manifest['version'], now(), f'{manifest["title"]} {manifest["version"]}', actor, now()))
        audit(executor, db, actor, 'controller', f'{owner}/{repo}', 'package source', 'connected',
              f'{manifest["name"]} {manifest["version"]} at {sha[:12]}' + ('' if added else ' (already registered)'))
    return {'source': source_id, 'name': manifest['name'], 'version': manifest['version']}


def refresh_source(executor, actor, request):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM package_sources WHERE id=?', (text(request, 'source', 16, True),)).fetchone()
    if row is None:
        raise ControlError('Package source not found')
    row = dict(row)
    sha, manifest = github_manifest(executor, row, unseal(executor, 'github', row['id'], row['secret']))
    if manifest['name'] != row['name']:
        raise ControlError(f'The repository now publishes {manifest["name"]}, not {row["name"]}')
    added = register(executor, actor, manifest)
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE package_sources SET revision=?, version=?, checked=?, detail=? WHERE id=?',
                   (sha, manifest['version'], now(), f'{manifest["title"]} {manifest["version"]}', row['id']))
        audit(executor, db, actor, 'controller', f'{row["owner"]}/{row["repo"]}', 'package source',
              'new version' if added else 'checked', f'{manifest["version"]} at {sha[:12]}')
    return {'source': row['id'], 'version': manifest['version'], 'new': added}


# Cloudflare: DNS records for connected zones -----------------------------------------------------------------

def connect_zone(executor, actor, request):
    zone = text(request, 'zone', 253, True).lower().rstrip('.')
    token = request.get('token') if isinstance(request.get('token'), str) else ''
    token = token.strip()
    if not ZONE.fullmatch(zone):
        raise ControlError('Enter the domain as it appears in Cloudflare, for example vlyntro.com')
    if not re.fullmatch(r'[A-Za-z0-9_-]{30,80}', token):
        raise ControlError('Paste a Cloudflare API token with DNS edit permission for this zone')
    found = call(executor, 'Cloudflare', CLOUDFLARE, 'GET', '/zones', token, query={'name': zone})
    result = [item for item in (found.get('result') or []) if item.get('name') == zone] if isinstance(found, dict) else []
    if len(result) != 1 or not re.fullmatch(r'[0-9a-f]{32}', str(result[0].get('id', ''))):
        raise ControlError(f'The token cannot see the {zone} zone')
    zone_id = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM dns_zones WHERE zone=?', (zone,)).fetchone():
            raise ControlError('This zone is already connected')
        db.execute("INSERT INTO dns_zones (id, zone, zone_id, secret, status, checked, actor, created) VALUES (?,?,?,?,?,?,?,?)",
                   (zone_id, zone, result[0]['id'], seal(executor, 'dns', zone_id, token), result[0].get('status', 'active'),
                    now(), actor, now()))
        audit(executor, db, actor, 'controller', zone, 'dns zone', 'connected')
    return {'zone': zone_id}


def zone_for(executor, hostname):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM dns_zones')]
    matches = [row for row in rows if hostname == row['zone'] or hostname.endswith('.' + row['zone'])]
    return max(matches, key=lambda row: len(row['zone'])) if matches else None


def ensure_record(executor, zone, hostname, address):
    """Create an A record pointing at the server, or accept one that already does. Never changes or deletes a record."""
    token = unseal(executor, 'dns', zone['id'], zone['secret'])
    path = f'/zones/{zone["zone_id"]}/dns_records'
    existing = call(executor, 'Cloudflare', CLOUDFLARE, 'GET', path, token, query={'type': 'A', 'name.exact': hostname})
    records = existing.get('result') or [] if isinstance(existing, dict) else []
    if records:
        contents = sorted({item.get('content') for item in records})
        if contents == [address]:
            return 'already points to the server'
        raise ControlError(f'{hostname} already points to {", ".join(map(str, contents))}. Deploy never changes an existing record; '
                           'update it in Cloudflare or choose another domain.')
    created = call(executor, 'Cloudflare', CLOUDFLARE, 'POST', path, token,
                   {'type': 'A', 'name': hostname, 'content': address, 'ttl': 1, 'proxied': False,
                    'comment': 'Managed by Vlyntro Deploy'}, ok=(200, 201))
    if not isinstance(created, dict) or not created.get('success', True):
        raise ControlError('Cloudflare did not create the record')
    return 'record created'


def ensure_owned_record(executor, instance_id, hostname, address):
    """Persist intent before the first POST. A retry can recover only its own record."""
    zone = zone_for(executor, hostname)
    if not zone or zone['status'] != 'active':
        raise ControlError(f'Connect an active Cloudflare zone for {hostname}')
    with executor.store.connection(write=True) as db:
        db.execute('INSERT OR IGNORE INTO application_dns (hostname, instance, zone, address, marker) VALUES (?,?,?,?,?)',
                   (hostname, instance_id, zone['id'], address, 'Vlyntro Deploy ' + secrets.token_hex(16)))
        intent = dict(db.execute('SELECT * FROM application_dns WHERE hostname=?', (hostname,)).fetchone())
        if (intent['instance'], intent['zone'], intent['address']) != (instance_id, zone['id'], address):
            raise ControlError(f'The managed DNS reservation for {hostname} needs review')
    token = unseal(executor, 'dns', zone['id'], zone['secret'])
    path = f'/zones/{zone["zone_id"]}/dns_records'
    response = call(executor, 'Cloudflare', CLOUDFLARE, 'GET', path, token, query={'name.exact': hostname})
    records = response.get('result') if isinstance(response, dict) else None
    if (not isinstance(records, list) or response.get('success') is not True
            or (response.get('result_info') or {}).get('total_pages', 1) > 1):
        raise ControlError('Cloudflare did not confirm the hostname lookup')
    if not records and not intent['record']:
        created = call(executor, 'Cloudflare', CLOUDFLARE, 'POST', path, token,
                       {'type': 'A', 'name': hostname, 'content': address, 'ttl': 1, 'proxied': False,
                        'comment': intent['marker']}, ok=(200, 201))
        if not isinstance(created, dict) or created.get('success') is not True:
            raise ServiceError('Cloudflare did not confirm creation. Checking again before retrying.', True)
        records = [created.get('result')]
    record = records[0] if len(records) == 1 else None
    if (not isinstance(record, dict) or not re.fullmatch(r'[a-f0-9]{32}', str(record.get('id', '')))
            or record.get('name') != hostname or record.get('type') != 'A' or record.get('content') != address
            or record.get('proxied') is not False or record.get('comment') != intent['marker']
            or (intent['record'] and intent['record'] != record['id'])):
        raise ControlError(f'{hostname} has a conflicting or changed Cloudflare record. Review it in Cloudflare.')
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE application_dns SET record=? WHERE hostname=? AND instance=? AND (record=? OR record=?)',
                   (record['id'], hostname, instance_id, '', record['id']))
    return 'managed record confirmed'


# The deployment wizard ---------------------------------------------------------------------------------

def deployment(db, instance_id, kind, steps, actor, detail=''):
    deploy_id = secrets.token_hex(8)
    db.execute("INSERT INTO deployments (id, instance, kind, status, steps, detail, actor, created, updated) "
               "VALUES (?,?,?,'running',?,?,?,?,?)",
               (deploy_id, instance_id, kind, json.dumps([{'key': key, 'status': 'pending', 'detail': ''} for key in steps]),
                detail, actor, now(), now()))
    return deploy_id


def server_choice(executor, value, project):
    """An online server that accepts the project, or a server Deploy bought that is still being set up."""
    if value.startswith('purchase:'):
        with executor.store.connection() as db:
            row = db.execute("SELECT host, status FROM provisions WHERE id=?", (value.split(':', 1)[1][:16],)).fetchone()
        if row is None or row['status'] not in ('approved', 'creating', 'created'):
            raise ControlError('Choose a purchase that is approved or created')
        return row['host'], True
    lifecycle.capable(executor, value, project)
    return value, False


def address_of(executor, host):
    row = next((item for item in executor.fleet.servers() if item['host'] == host), None)
    return (row or {}).get('address', '')


def review_repository(executor, actor, request):
    owner, repo = text(request, 'owner', 39, True), text(request, 'repo', 100, True)
    branch = text(request, 'branch', 100, True)
    root = text(request, 'root', 160)
    token = text(request, 'token', 2048)
    if not OWNER.fullmatch(owner) or not REPO.fullmatch(repo) or repo in ('.', '..'):
        raise ControlError('Enter the GitHub owner and repository name')
    if not REF.fullmatch(branch) or '..' in branch or not repositories.ROOT.fullmatch(root):
        raise ControlError('Enter a branch and a relative application directory')
    if token and not GITHUB_TOKEN.fullmatch(token):
        raise ControlError('Paste a read-only GitHub token for the selected repository')
    repository = f'{owner}/{repo}'.lower()
    trusted = trusted_policy(executor, repository)
    # A repository the connected GitHub App lists is read with its short-lived installation token.
    token = token or github_app().token_for(executor, repository)
    if branch != trusted['branch']:
        raise ControlError('Choose the approved branch for this repository')
    target = text(request, 'instance', 16)
    current = None
    if target:
        # An update keeps the application's repository, branch and directory; only the commit changes.
        current = managed(executor, target, ('active', 'staged'))
        source = current['spec'].get('repository') or {}
        if (source.get('repository'), source.get('branch'), source.get('root')) != (repository, branch, root):
            raise ControlError('An update must use the repository, branch and directory this application was deployed from')

    def get(path, query=None):
        result = call(executor, 'GitHub', GITHUB, 'GET', path, token, query=query)
        if not isinstance(result, dict):
            raise ControlError('GitHub returned an unreadable response')
        return result

    download = getattr(executor, 'artifact_download', repositories.download)
    release = repositories.inspect(get, lambda path: download(path, token), repository, branch, root, trusted)
    if current:
        if release['revision'] == current['version']:
            raise ControlError(f'{current["project"]} already runs {release["revision"][:12]}, the latest successful build')
        running = lifecycle.template(executor, current['template'], current['version'])
        if package.upstream(release['manifest'], {'project': 'x'}) != package.upstream(running, {'project': 'x'}):
            raise ControlError('The new release listens on a different port. Deploy it as a new application.')
        release['update_of'] = current['id']
    review = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        db.execute("DELETE FROM repository_reviews WHERE expires<? AND instance=''", (now(),))
        db.execute('INSERT INTO repository_reviews (id, actor, expires, release) VALUES (?,?,?,?)',
                   (review, actor, now() + repositories.REVIEW_LIFETIME, json.dumps(release)))
    return {'review': review, **{key: value for key, value in release.items() if key != 'manifest'}}


def github_app():
    import github_app as module  # Imported late: github_app builds on this module.
    return module


def trusted_policy(executor, repository):
    """The administrator's environment entry, else an operator's approval made through Connect GitHub."""
    return repositories.policy(repository, github_app().approved_policy(executor, repository))


def repository_review_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM repository_reviews WHERE id=?',
                         (text(request, 'review', 16, True),)).fetchone()
    if not operator or not row or row['actor'] != actor or row['expires'] < now() or row['instance']:
        raise ControlError('Repository review not found')
    servers = [{'host': item['host'], 'label': item['label']} for item in executor.fleet.servers()
               if item['presence'] == 'online' and item['environment'] in ('staging', 'development', 'isolated')
               and executor.fleet.capabilities(item['host']).get('repository_stage')]
    release = json.loads(row['release'])
    current = {}
    if release.get('update_of'):
        app = lifecycle.instance_row(executor, release['update_of'])
        current = {'instance': app['id'], 'project': app['project'], 'version': app['version'], 'status': app['status']}
    return {'review': row['id'], 'servers': [] if current else servers, 'current': current,
            'framework_label': repositories.FRAMEWORKS[release.get('framework', 'nextjs')]['label'],
            'data': appspec.summary(release['manifest']),
            **{key: value for key, value in release.items() if key != 'manifest'}}


def deploy_repository(executor, actor, request):
    approved = approved_review(executor, actor, request)
    if approved.get('update_of'):
        raise ControlError('This review updates an existing application')
    server = text(request, 'server', 80, True)
    if server.startswith('purchase:'):
        raise ControlError('Choose an enrolled staging server')
    target = next((item for item in executor.fleet.servers() if item['host'] == server), {})
    namespace = os.environ.get('VLYNTRO_APPLICATION_NAMESPACE') or 'apps.vlyntro.com'
    try:
        address = ipaddress.IPv4Address(target.get('address', ''))
    except ValueError:
        raise ControlError('The staging server needs an IPv4 address') from None
    if target.get('environment') not in ('staging', 'development', 'isolated') or (not address.is_global and not namespace.endswith('.test')):
        raise ControlError('Choose a non-production server with a public IPv4 address')
    if not executor.fleet.capabilities(server).get('repository_stage'):
        raise ControlError('The target agent has not enabled repository staging')
    if not package.HOSTNAME.fullmatch(namespace) or not zone_for(executor, namespace):
        raise ControlError('Connect the automatic application domain in Settings')
    slug = package.slugify(text(request, 'slug', 30, True))
    manifest = approved['manifest']
    return deploy(executor, actor, {'template': manifest['name'], 'version': manifest['version'],
                                   'slug': slug, 'environment': 'development', 'server': server, 'size': request.get('size'),
                                   'domain': text(request, 'domain', 200), 'backups': 'off'},
                  repository=(approved['review'], approved, namespace))


def approved_review(executor, actor, request):
    review = repository_review_view(executor, actor, True, request)
    with executor.store.connection() as db:
        approved = json.loads(db.execute('SELECT release FROM repository_reviews WHERE id=?', (review['review'],)).fetchone()[0])
    trusted = trusted_policy(executor, approved['repository'])
    if repositories.policy_digest(trusted) != approved['policy_digest']:
        raise ControlError('Repository policy changed. Review the release again.')
    return {**approved, 'review': review['review']}


def evidence(release):
    """What Deploy keeps about a reviewed release: provenance, never the token or the manifest body."""
    return {key: value for key, value in release.items() if key not in ('manifest', 'review', 'update_of')}


def register_release(db, manifest, digest, actor):
    """Each commit registers once, immutably. A different manifest for the same commit is refused."""
    db.execute("INSERT OR IGNORE INTO templates VALUES (?,?,?,?,?,'active',?,?)",
               (manifest['name'], manifest['version'], manifest['title'], json.dumps(manifest), digest, actor, now()))
    if tuple(db.execute('SELECT digest, status FROM templates WHERE name=? AND version=?',
                        (manifest['name'], manifest['version'])).fetchone()) != (digest, 'active'):
        raise ControlError('This commit is already registered with a different immutable release')


def update_repository(executor, actor, request):
    """Move a staged repository application to a newly reviewed commit, through the agent's fail-closed upgrade."""
    approved = approved_review(executor, actor, request)
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    released(row)
    if approved.get('update_of') != row['id']:
        raise ControlError('This review was made for another application')
    if str(request.get('confirmation', '')).strip() != f'UPDATE {row["project"]}':
        raise ControlError(f'Type UPDATE {row["project"]} to update')
    if not executor.fleet.capabilities(row['server']).get('repository_stage'):
        raise ControlError('The target agent has not enabled repository staging')
    manifest, revision = approved['manifest'], approved['revision']
    if revision == row['version']:
        raise ControlError(f'{row["project"]} already runs this commit')
    # The agent refuses it too: an update never drops the database, changes its major version or orphans a volume.
    package.compatible(lifecycle.template(executor, row['template'], row['version']), manifest)
    job = secrets.token_hex(16)
    with executor.store.connection(write=True) as db:
        if not db.execute("UPDATE repository_reviews SET instance=? WHERE id=? AND actor=? AND expires>=? AND instance=''",
                          (row['id'], approved['review'], actor, now())).rowcount:
            raise ControlError('The release review expired or was already used')
        register_release(db, manifest, approved['manifest_digest'], actor)
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'upgrade', {'manifest': manifest, 'rollback': False},
                                    f'Updating {row["version"][:12]} → {revision[:12]}', job)
    if queued is None:
        with executor.store.connection(write=True) as db:
            db.execute('UPDATE repository_reviews SET instance=? WHERE id=?', ('', approved['review']))
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        spec = json.loads(db.execute('SELECT spec FROM instances WHERE id=?', (row['id'],)).fetchone()[0])
        spec.setdefault('releases', {})[revision] = evidence(approved)
        db.execute('UPDATE instances SET spec=?, updated=? WHERE id=?', (json.dumps(spec), now(), row['id']))
        history(db, row['id'], 'update', actor, f'{row["version"]} → {revision}', job)
        audit(executor, db, actor, row['server'], row['project'], 'deployment', 'update requested',
              f'{approved["repository"]} {revision[:12]} run {approved["run"]}')
    return {'job': job, 'instance': row['id']}


def deploy(executor, actor, request, *, repository=None):
    name, version = text(request, 'template', 40, True), text(request, 'version', 40)
    if package.REPOSITORY_PACKAGE.fullmatch(name) and not repository:
        raise ControlError('Review the GitHub release through the repository deployment wizard')
    manifest = repository[1]['manifest'] if repository else lifecycle.template(executor, name, version)
    environment = text(request, 'environment', 20) or 'production'
    if environment not in ENVIRONMENTS:
        raise ControlError('Choose production, demo or development')
    kind, profile = ENVIRONMENTS[environment]
    slug = package.slugify(text(request, 'slug', 30, True))
    prefix = PREFIXES.get(environment) or CATEGORY_PREFIX[category(manifest)]
    project = prefix + slug
    customer_id = text(request, 'customer', 16)
    company = lifecycle.customer(executor, customer_id)['company'] if customer_id else 'Vlyntro'
    server, waiting = server_choice(executor, text(request, 'server', 80, True), project)
    custom = text(request, 'domain', 200).lower().rstrip('.')
    instance_id, job = secrets.token_hex(8), secrets.token_hex(16)
    domain = (f'{slug}-stage-{instance_id}.{repository[2]}' if repository
              else custom or f'{slug}.{lifecycle.setting(executor, "demo_domain")}')
    if not package.HOSTNAME.fullmatch(domain):
        raise ControlError('Enter the domain as a hostname, for example crm.northwind.example')
    roles = manifest['public']['roles']
    primary = manifest['public']['primary']
    if repository:
        hostnames = {'app': domain}
        if custom:
            if custom == repository[2] or custom.endswith('.' + repository[2]):
                raise ControlError('Choose a custom domain outside the automatic application namespace')
            hostnames['custom'] = custom
    else:
        hostnames = {role: domain if role == primary else f'{role}.{domain}' for role in roles}
    size = text(request, 'size', 10) or 'standard'
    if size not in SIZES:
        raise ControlError('Choose a size')
    backup_choice = text(request, 'backups', 12) or ('daily' if environment == 'production' else 'off')
    if backup_choice not in BACKUP_CHOICES or (environment == 'production' and backup_choice == 'off'):
        raise ControlError('Production is always backed up: choose daily or every six hours')
    dns_mode = ('managed' if repository else 'cloudflare'
                if zone_for(executor, domain) and request.get('dns', 'on') in ('on', 'true', True) else 'manual')
    branding = {key: text(request, f'branding.{key}', 200) for key in manifest['branding']}
    branding = {key: value for key, value in branding.items() if value}
    if 'company' in manifest['branding'] and not branding.get('company'):
        branding['company'] = company
    modules = [key for key in manifest['modules'] if request.get(f'module.{key}') in ('on', 'true', True)]
    instance = package.check_instance(manifest, {'profile': profile, 'project': project, 'branding': branding, 'modules': modules,
                                                 'hostnames': hostnames, 'size': size,
                                                 **({'activation': 'staged'} if profile == 'production' else {})})
    login_email = text(request, 'login_email', 120) or f'owner@{domain}'
    if not lifecycle.EMAIL.fullmatch(login_email):
        raise ControlError('Enter a valid login email')
    login = {'email': login_email, 'password': secrets.token_urlsafe(18), 'gate_user': slug[:24]}
    gate = profile == 'demo'
    steps = ['provision', 'dns', 'https', 'backups']
    spec = {'branding': branding, 'modules': modules, 'gate': gate, 'sample_data': environment == 'demo',
            'login_email': login_email, 'gate_user': login['gate_user'], 'category': category(manifest),
            'deploy': {'size': size, 'backups': backup_choice, 'dns': dns_mode, 'environment': environment}}
    with executor.store.connection(write=True) as db:
        if repository:
            reviewed = db.execute("UPDATE repository_reviews SET instance=? WHERE id=? AND actor=? AND expires>=? AND instance=''",
                                  (instance_id, repository[0], actor, now())).rowcount
            if not reviewed:
                raise ControlError('The release review expired or already has a deployment')
            spec['repository'] = evidence(repository[1])
            spec['releases'] = {manifest['version']: spec['repository']}
            register_release(db, manifest, repository[1]['manifest_digest'], actor)
        if customer_id and not db.execute('SELECT 1 FROM customers WHERE id=?', (customer_id,)).fetchone():
            raise ControlError('Customer not found')
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (server, project)).fetchone():
            raise ControlError(f'{project} already exists on {server}. Choose another short name.')
        for hostname in set(hostnames.values()):
            if db.execute(f"SELECT 1 FROM instances WHERE hostnames LIKE ? AND status IN {ACTIVE}",
                          (f'%"{hostname}"%',)).fetchone():
                raise ControlError(f'{hostname} is already used by another application')
        db.execute("INSERT INTO instances VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'')",
                   (instance_id, customer_id, server, project, kind, manifest['name'], manifest['version'],
                    'waiting for server' if waiting else 'provisioning', json.dumps(hostnames), json.dumps(spec),
                    now() + 14 * 86400 if environment == 'demo' else 0, now(), now(), job))
        reveal = ({'password': login['password'], 'gate_user': login['gate_user'], 'repository_stage': True}
                  if repository else login)
        lifecycle.stash(db, instance_id, 'login', {**reveal, 'url': f'https://{domain}'}, actor, executor.fleet.identity.box_public)
        deploy_id = deployment(db, instance_id, 'deploy', steps, actor,
                               f'{manifest["title"]} {manifest["version"]} for {company}, {environment}')
        db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
        audit(executor, db, actor, server, project, 'deployment', 'requested', f'{manifest["title"]} {manifest["version"]} → {domain}')
    if not waiting and not repository:
        queue_provision(executor, actor, instance_id)
    return {'instance': instance_id, 'deployment': deploy_id, 'project': project, 'server': server, 'waiting': waiting}


def queue_provision(executor, actor, instance_id):
    row = lifecycle.instance_row(executor, instance_id)
    manifest = lifecycle.template(executor, row['template'], row['version'])
    spec = row['spec']
    released = bool(spec.get('production_release'))
    if released:
        # Phase 7: a release promoted from staging. Checked again here, because the server may have changed since.
        target = next((item for item in executor.fleet.servers() if item['host'] == row['server']), {})
        if target.get('environment') != 'production' or not executor.fleet.capabilities(row['server']).get('repository_release'):
            raise ControlError('The production server no longer accepts repository releases')
    elif spec.get('repository'):
        if not executor.fleet.capabilities(row['server']).get('repository_stage'):
            raise ControlError('The target agent has not enabled repository staging')
        target = next((item for item in executor.fleet.servers() if item['host'] == row['server']), {})
        if target.get('environment') not in ('staging', 'development', 'isolated'):
            raise ControlError('Repository staging requires a non-production server')
    with executor.store.connection() as db:
        stashed = db.execute("SELECT sealed FROM reveals WHERE instance=? AND purpose='login' ORDER BY created DESC LIMIT 1",
                             (instance_id,)).fetchone()
    login = {'email': spec['login_email'], 'password': secrets.token_urlsafe(18), 'gate_user': spec['gate_user']}
    if stashed:
        plain, _ = vault.open_bytes(base64.b64decode(stashed[0]), executor.fleet.identity.box, context={'reveal': 'login'})
        login = {key: value for key, value in json.loads(plain).items() if key in ('email', 'password', 'gate_user')}
    profile = ENVIRONMENTS[spec['deploy']['environment']][1]
    instance = package.check_instance(manifest, {'profile': profile, 'project': row['project'], 'branding': spec['branding'],
                                                 'modules': spec['modules'], 'hostnames': row['hostnames'],
                                                 'size': spec['deploy']['size'],
                                                 **({'repository_release': True} if released else
                                                    {'repository_stage': True} if spec.get('repository') else {}),
                                                 **({'activation': 'staged'} if profile == 'production' else {})})
    sealed = lifecycle.seal_for(lifecycle.box_key(executor, row['server']), login, row['job'], 'login')
    args = {'manifest': manifest, 'instance': instance, 'login': sealed, 'gate': spec['gate'], 'sample_data': spec['sample_data'],
            **({'supplied': spec['supplied_sealed']} if released and spec.get('supplied_sealed') else {})}
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'provision', args,
                                    f'Deploying {manifest["title"]} {manifest["version"]}', row['job'])
    if queued is None:
        raise ControlError('Another job is active for this project')
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE instances SET status='provisioning', updated=? WHERE id=?", (now(), instance_id))
        mark(db, instance_id, 'provision', 'running', 'Provisioning on ' + row['server'])


# The pipeline after provisioning ----------------------------------------------------------------------------

def current(db, instance_id, kind='deploy'):
    row = db.execute("SELECT * FROM deployments WHERE instance=? AND kind=? ORDER BY created DESC LIMIT 1",
                     (instance_id, kind)).fetchone()
    return dict(row) if row else None


def mark(db, instance_id, key, status, detail='', kind='deploy'):
    row = current(db, instance_id, kind)
    if row is None:
        return
    steps = json.loads(row['steps'])
    for step in steps:
        if step['key'] == key:
            step.update(status=status, detail=detail[:300], at=now())
    overall = ('failed' if any(step['status'] == 'failed' for step in steps) else
               'succeeded' if all(step['status'] in ('done', 'skipped') for step in steps) else 'running')
    db.execute('UPDATE deployments SET steps=?, status=?, updated=? WHERE id=?', (json.dumps(steps), overall, now(), row['id']))


def step_of(row, key):
    return next((step for step in json.loads(row['steps']) if step['key'] == key), {})


def job_status(db, job_id):
    row = db.execute('SELECT status, detail, result FROM jobs WHERE id=?', (job_id,)).fetchone()
    return (row['status'], row['detail'], json.loads(row['result'] or '{}')) if row else ('missing', '', {})


def pump(executor):
    """Advance every running deployment one step. Cheap when there is nothing to do."""
    with executor.store.connection() as db:
        running = [dict(row) for row in db.execute(
            "SELECT d.*, i.server, i.project, i.status AS instance_status, i.hostnames, i.spec, i.job AS provision_job "
            "FROM deployments d JOIN instances i ON i.id = d.instance WHERE d.status='running' AND d.kind='deploy'")]
    for row in running:
        try:
            advance(executor, row)
        except ControlError as error:
            with executor.store.connection(write=True) as db:
                pending = next((step['key'] for step in json.loads(row['steps']) if step['status'] in ('pending', 'running')), None)
                if pending:
                    mark(db, row['instance'], pending, 'failed', str(error))
                    if pending == 'provision' and json.loads(row['spec']).get('repository'):
                        db.execute("UPDATE instances SET status='failed', updated=?, detail=? WHERE id=? AND status='provisioning'",
                                   (now(), str(error)[:300], row['instance']))


def advance(executor, row):
    instance_id, server, project = row['instance'], row['server'], row['project']
    spec, hostnames = json.loads(row['spec']), json.loads(row['hostnames'])
    choice = spec.get('deploy', {})
    actor = row['actor']
    if row['instance_status'] == 'waiting for server':
        try:
            lifecycle.capable(executor, server, project)
        except ControlError:
            return
        queue_provision(executor, actor, instance_id)
        return
    provision = step_of(row, 'provision')
    if provision.get('status') in ('pending', 'running'):
        if spec.get('repository'):
            with executor.store.connection() as db:
                status, _, _ = job_status(db, row['provision_job'])
            if status == 'missing':
                queue_provision(executor, actor, instance_id)
                return
        with executor.store.connection(write=True) as db:
            status, detail, _ = job_status(db, row['provision_job'])
            if status == 'succeeded':
                mark(db, instance_id, 'provision', 'done', detail)
            elif status in ('failed', 'needs review', 'cancelled'):
                mark(db, instance_id, 'provision', 'failed', detail)
            elif provision.get('status') == 'pending':
                mark(db, instance_id, 'provision', 'running', 'Provisioning on ' + server)
        return
    if provision.get('status') != 'done':
        return
    dns = step_of(row, 'dns')
    if dns.get('status') in ('pending', 'running'):
        advance_dns(executor, row, choice, hostnames, dns)
        return
    https = step_of(row, 'https')
    if https.get('status') in ('pending', 'running'):
        advance_health(executor, row, https)
        return
    if step_of(row, 'backups').get('status') == 'pending':
        configure_backups(executor, row, choice)


def advance_dns(executor, row, choice, hostnames, step):
    if 'dns-check' not in executor.remote_actions(row['server'], row['project']):
        return
    address = address_of(executor, row['server'])
    names = sorted(set(hostnames.values()))
    if choice.get('dns') == 'managed' and not step.get('created'):
        if step.get('retry_at', 0) > now():
            return
        try:
            if str(ipaddress.IPv4Address(address)) != address:
                raise ValueError
        except ValueError:
            raise ControlError('The target server no longer has a valid IPv4 address') from None
        try:
            records = [f'{hostnames["app"]}: {ensure_owned_record(executor, row["instance"], hostnames["app"], address)}']
            if hostnames.get('custom'):
                host = hostnames['custom']
                records.append(f'{host}: add an A record pointing to {address}')
        except ServiceError as error:
            attempts = step.get('api_attempts', 0) + 1
            if not error.retryable or attempts >= 10:
                raise
            with executor.store.connection(write=True) as db:
                mark(db, row['instance'], 'dns', 'running', 'Cloudflare is unavailable. Retrying the hostname lookup.')
                set_step(db, row['instance'], 'dns', api_attempts=attempts, retry_at=now() + min(900, 60 * 2 ** (attempts - 1)))
            return
        with executor.store.connection(write=True) as db:
            detail = '; '.join(records)
            mark(db, row['instance'], 'dns', 'running', detail)
            set_step(db, row['instance'], 'dns', created=True, address=address)
            audit(executor, db, row['actor'], row['server'], row['project'], 'dns', 'records ensured', detail)
        return
    if choice.get('dns') == 'managed' and step.get('address') != address:
        raise ControlError('The server address changed during DNS setup. Review the DNS reservation.')
    if choice.get('dns') == 'cloudflare' and not step.get('created'):
        if not address:
            raise ControlError('Record the server’s public address so DNS can point to it')
        notes = []
        for host in names:
            zone = zone_for(executor, host)
            if zone is None:
                raise ControlError(f'No connected zone covers {host}')
            notes.append(f'{host}: {ensure_record(executor, zone, host, address)}')
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'dns', 'running', '; '.join(notes))
            current_row = current(db, row['instance'])
            steps = json.loads(current_row['steps'])
            for item in steps:
                if item['key'] == 'dns':
                    item['created'] = True
            db.execute('UPDATE deployments SET steps=? WHERE id=?', (json.dumps(steps), current_row['id']))
            audit(executor, db, row['actor'], row['server'], row['project'], 'dns', 'records ensured', '; '.join(notes))
        return
    check = step.get('job')
    with executor.store.connection(write=True) as db:
        if check:
            status, detail, result = job_status(db, check)
            if status in ('queued', 'dispatched', 'running'):
                return
            checks = result.get('dns', {})
            verified = set(checks) == set(names) and all(
                check.get('ready') and check.get('addresses') == [address] for check in checks.values())
            if status == 'succeeded' and result.get('ready') and (choice.get('dns') != 'managed' or verified):
                mark(db, row['instance'], 'dns', 'done', detail)
                set_step(db, row['instance'], 'dns', checks=checks)
                return
            if checks:
                set_step(db, row['instance'], 'dns', checks=checks)
            if step.get('at', 0) > now() - 60:
                return
    if not address:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'dns', 'running', 'Waiting for the server’s public address')
        return
    job = executor.store.enqueue('system:deploy', row['server'], row['project'], 'dns-check',
                                 {'hostnames': names, 'expected': [address]}, 'Checking DNS for ' + ', '.join(names))
    if job:
        with executor.store.connection(write=True) as db:
            record = ', '.join(f'{host} A {address}' for host in names)
            mark(db, row['instance'], 'dns', 'running',
                 f'Add this record while Deploy checks DNS: {hostnames["custom"]} A {address}'
                 if choice.get('dns') == 'managed' and hostnames.get('custom') else
                 'Checking that DNS points to the server' if choice.get('dns') != 'manual' else f'Create this record: {record}')
            set_step(db, row['instance'], 'dns', job=job)


def set_step(db, instance_id, key, kind='deploy', **values):
    row = current(db, instance_id, kind)
    steps = json.loads(row['steps'])
    for item in steps:
        if item['key'] == key:
            item.update(values)
    db.execute('UPDATE deployments SET steps=? WHERE id=?', (json.dumps(steps), row['id']))


def advance_health(executor, row, step):
    spec = json.loads(row['spec'])
    released = bool(spec.get('production_release'))
    strict = bool(spec.get('repository')) and not released
    hostnames = set(json.loads(row['hostnames']).values())
    if 'health-check' not in executor.remote_actions(row['server'], row['project']):
        return
    check = step.get('job')
    with executor.store.connection(write=True) as db:
        if check:
            status, detail, result = job_status(db, check)
            if status in ('queued', 'dispatched', 'running'):
                return
            probes = result.get('hosts', {})
            trusted = lambda host, probe: (probe.get('certificate') == 'public' or host.endswith('.test')
                                           and probe.get('certificate') == 'internal')
            verified = set(probes) == hostnames and all(
                (200 <= int(probe.get('status') or 0) < 400 if released else probe.get('verified')) and trusted(host, probe)
                for host, probe in probes.items())
            if status == 'succeeded' and result.get('healthy') and (verified or not (strict or released)):
                mark(db, row['instance'], 'https', 'done', detail)
                set_step(db, row['instance'], 'https', checks=probes)
                return
            if probes:
                set_step(db, row['instance'], 'https', checks=probes)
            if step.get('attempts', 0) >= HEALTH_ATTEMPTS:
                mark(db, row['instance'], 'https', 'failed', f'Not healthy after {HEALTH_ATTEMPTS} checks: {detail}')
                return
            if step.get('at', 0) > now() - 30:
                return
    job_id, args = secrets.token_hex(16), {}
    if strict:
        with executor.store.connection() as db:
            secret = db.execute("SELECT sealed FROM reveals WHERE instance=? AND purpose='login' AND expires>=? ORDER BY created DESC LIMIT 1",
                                (row['instance'], now())).fetchone()
        if secret is None:
            raise ControlError('The staging health credential expired before verification finished')
        plain, _ = vault.open_bytes(base64.b64decode(secret[0]), executor.fleet.identity.box, context={'reveal': 'login'})
        login = json.loads(plain)
        args['repository_probe'] = lifecycle.seal_for(lifecycle.box_key(executor, row['server']),
                                                      {key: login[key] for key in ('gate_user', 'password')},
                                                      job_id, 'repository-probe')
    job = executor.store.enqueue('system:deploy', row['server'], row['project'], 'health-check', args, 'Checking HTTPS and health', job=job_id)
    if job:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'https', 'running', 'Checking HTTPS and the health path from the server')
            set_step(db, row['instance'], 'https', job=job, attempts=step.get('attempts', 0) + 1)


def configure_backups(executor, row, choice):
    every = BACKUP_CHOICES.get(choice.get('backups', 'off'), 0)
    if not every:
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'backups', 'skipped', 'No backups for this environment')
        return
    if not backups.configured(executor):
        with executor.store.connection(write=True) as db:
            mark(db, row['instance'], 'backups', 'skipped', 'Not protected: no backup server is configured yet. Set it up under Settings.')
        return
    policy = backups.policy_row(executor, row['server'], row['project'])
    if policy is None:
        if json.loads(row['spec']).get('deploy', {}).get('environment') != 'production':
            backups.protect_now(executor, row['actor'], {'server': row['server'], 'project': row['project']})
        return  # Production is protected automatically when it is provisioned; the policy appears shortly.
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE backup_policies SET every=?, updated=? WHERE server=? AND project=?', (every, now(), row['server'], row['project']))
        mark(db, row['instance'], 'backups', 'done', f'Backed up every {every // 3600} hours')


# Stage 7: managing an application -------------------------------------------------------------------------

def managed(executor, instance_id, states=('active', 'staged', 'suspended')):
    row = lifecycle.instance_row(executor, instance_id)
    if row['status'] not in states:
        raise ControlError(f'This application is {row["status"]}')
    return row


def history(db, instance_id, kind, actor, detail, job, steps=('run',)):
    deploy_id = deployment(db, instance_id, kind, steps, actor, detail)
    db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
    return deploy_id


def set_secrets(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True))
    manifest = lifecycle.template(executor, row['template'], row['version'])
    declared = {name: entry for name, entry in manifest['env'].items() if entry.get('supply')}
    values = {}
    for key, value in request.items():
        if key.startswith('secret.') and isinstance(value, str) and value.strip():
            name = key[len('secret.'):]
            if name not in declared or not SECRET_NAME.fullmatch(name):
                raise ControlError(f'{name} is not a variable this package declares')
            values[name] = value.strip()
    remove = [name for name in str(request.get('remove', '')).split(',') if name.strip()]
    remove = [name.strip() for name in remove]
    if set(remove) - set(declared):
        raise ControlError('Only declared variables can be removed')
    if not values and not remove:
        raise ControlError('Enter at least one value to set or choose one to remove')
    job = secrets.token_hex(16)
    sealed = lifecycle.seal_for(lifecycle.box_key(executor, row['server']), values, job, 'supplied') if values else None
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'configure', {'supplied': sealed, 'remove': remove},
                                    'Updating ' + ', '.join(sorted(values) + [f'removing {name}' for name in remove]), job)
    if queued is None:
        raise ControlError('Another job is active for this application')
    labels = lambda names: ', '.join(declared[name].get('label', name) for name in sorted(names))
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'configure', actor, ('Changed ' + labels(values) if values else '') + (('; removed ' + labels(remove)) if remove else ''), job)
    return {'job': job}


def rotate_database(executor, actor, request):
    """New database credentials for an application: the agent changes the role's password, rewrites DATABASE_URL and
    restarts; if the application does not come back it puts the previous password back. A recovery point comes first."""
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    if row['spec'].get('repository') and row['spec'].get('production_release'):
        with executor.store.connection() as db:
            if db.execute('SELECT 1 FROM production_releases WHERE lock=?', (f'{row["server"]}/{row["project"]}',)).fetchone():
                raise ControlError('A production release is in progress for this application')
    if not lifecycle.template(executor, row['template'], row['version']).get('database'):
        raise ControlError('This application has no database')
    phrase = f'ROTATE {row["project"]}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to rotate the database credentials')
    job = executor.store.enqueue(actor, row['server'], row['project'], 'configure', {'rotate_database': True},
                                 'Rotating the database credentials')
    if job is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'configure', actor, 'Database credentials rotated', job)
        audit(executor, db, actor, row['server'], row['project'], 'database', 'credentials rotation requested')
    return {'job': job}


def versions(executor, name):
    with executor.store.connection() as db:
        return [dict(item) for item in db.execute("SELECT version, digest, at FROM templates WHERE name=? AND status='active' ORDER BY at DESC, rowid DESC",
                                                  (name,))]


def released(row):
    if row['spec'].get('production_release'):
        raise ControlError('This is a production release: promote a staged commit or roll back from its Releases tab')


def update(executor, actor, request, rollback=False):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    released(row)
    target = text(request, 'version', 40, True)
    if row['spec'].get('repository') and (not rollback or target not in row['spec'].get('releases', {})):
        raise ControlError('Review a new commit with Deploy a new commit. Rollback returns only to a release this application ran.')
    if target == row['version']:
        raise ControlError(f'{row["project"]} already runs {target}')
    manifest = lifecycle.template(executor, row['template'], target)
    job = secrets.token_hex(16)
    queued = executor.store.enqueue(actor, row['server'], row['project'], 'upgrade', {'manifest': manifest, 'rollback': rollback},
                                    f'{"Rolling back" if rollback else "Updating"} {row["version"]} → {target}', job)
    if queued is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'rollback' if rollback else 'update', actor, f'{row["version"]} → {target}', job)
    return {'job': job}


def rollback(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    released(row)
    if str(request.get('confirmation', '')).strip() != f'ROLL BACK {row["project"]}':
        raise ControlError(f'Type ROLL BACK {row["project"]} to roll back')
    with executor.store.connection() as db:
        last = db.execute("SELECT detail FROM deployments WHERE instance=? AND kind='update' AND status='succeeded' "
                          "ORDER BY created DESC LIMIT 1", (row['id'],)).fetchone()
    if last is None:
        raise ControlError('There is no earlier update to roll back')
    previous = last[0].split(' → ')[0]
    return update(executor, actor, {'instance': row['id'], 'version': previous}, rollback=True)


def upgraded(db, job, status, result):
    """Record the version an instance runs once the agent reports, and close its history entry."""
    if status == 'succeeded' and result.get('package'):
        version = result['package'].split('@', 1)[1]
        db.execute('UPDATE instances SET version=?, updated=? WHERE server=? AND project=? AND status IN (?, ?)',
                   (version, now(), job['server'], job['project'], 'active', 'staged'))
        for row in db.execute('SELECT id, spec FROM instances WHERE server=? AND project=? AND status IN (?, ?)',
                              (job['server'], job['project'], 'active', 'staged')).fetchall():
            spec = json.loads(row['spec'])
            if spec.get('repository') and version in spec.get('releases', {}):
                spec['repository'] = spec['releases'][version]
                db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps(spec), row['id']))


def finished(db, job, status, result):
    row = db.execute('SELECT id, instance, kind FROM deployments WHERE job=?', (job['id'],)).fetchone()
    if row is None or row['kind'] == 'deploy':
        return
    detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
    final = 'succeeded' if status == 'succeeded' else 'needs review' if status == 'needs review' else 'failed'
    steps = [{'key': 'run', 'status': 'done' if final == 'succeeded' else 'failed', 'detail': detail[:300], 'at': now()}]
    db.execute('UPDATE deployments SET status=?, steps=?, updated=? WHERE id=?', (final, json.dumps(steps), now(), row['id']))
    if row['kind'] == 'configure' and status == 'succeeded':
        instance = db.execute('SELECT spec FROM instances WHERE id=?', (row['instance'],)).fetchone()
        spec = json.loads(instance['spec'])
        spec['secrets_set'] = sorted(result.get('variables', []))
        db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps(spec), row['instance']))
    if row['kind'] == 'go-live' and status == 'succeeded':
        db.execute("UPDATE instances SET status='active', updated=? WHERE id=?", (now(), row['instance']))
    if row['kind'] == 'delete' and status == 'succeeded':
        db.execute("UPDATE instances SET status='deleted', updated=? WHERE id=?", (now(), row['instance']))
    if row['kind'] in ('archive', 'unarchive') and status == 'succeeded':
        target = 'archived' if row['kind'] == 'archive' else json.loads(
            db.execute('SELECT spec FROM instances WHERE id=?', (row['instance'],)).fetchone()['spec']).get('before_archive', 'active')
        db.execute('UPDATE instances SET status=?, updated=? WHERE id=?', (target, now(), row['instance']))


def clone(executor, actor, request):
    """A development copy on the same server, from the source's latest recovery point. The source's backup
    credentials never leave the server that already holds them; production-supplied values are not copied."""
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged', 'suspended', 'archived'))
    repository = backups.repository_row(executor, row['server'], row['project'])
    points = backups.recovery_points(executor, row['server'], row['project'])
    if repository is None or not points:
        raise ControlError('Back this application up first; a clone is made from its latest recovery point')
    slug = package.slugify(text(request, 'slug', 30) or row['project'].split('-', 1)[1] + '-copy')
    project = 'dev-' + slug
    lifecycle.capable(executor, row['server'], project)
    manifest = lifecycle.template(executor, row['template'], row['version'])
    domain = text(request, 'domain', 200).lower() or f'{slug}.{lifecycle.setting(executor, "demo_domain")}'
    if not package.HOSTNAME.fullmatch(domain):
        raise ControlError('Enter the domain as a hostname')
    hostnames = {role: domain if role == manifest['public']['primary'] else f'{role}.{domain}' for role in manifest['public']['roles']}
    instance = package.check_instance(manifest, {'profile': 'demo', 'project': project, 'branding': row['spec'].get('branding', {}),
                                                 'modules': row['spec'].get('modules', []), 'hostnames': hostnames})
    job, clone_id = secrets.token_hex(16), secrets.token_hex(8)
    spec = {**{key: value for key, value in row['spec'].items() if key not in ('secrets_set', 'deploy', 'before_archive')},
            'gate': False, 'cloned_from': row['id'], 'deploy': {'environment': 'development', 'size': 'small', 'backups': 'off',
                                                                'dns': 'manual'}}
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (row['server'], project)).fetchone():
            raise ControlError(f'{project} already exists. Choose another short name.')
        db.execute("INSERT INTO instances VALUES (?,?,?,?,'development',?,?,'provisioning',?,?,0,?,?,?,'')",
                   (clone_id, row['customer'], row['server'], project, manifest['name'], manifest['version'], json.dumps(hostnames),
                    json.dumps(spec), now(), now(), job))
        deploy_id = deployment(db, clone_id, 'deploy', ['provision', 'dns', 'https', 'backups'], actor,
                               f'Development copy of {row["project"]} from recovery point {points[0]["snapshot"][:8]}')
        db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
        audit(executor, db, actor, row['server'], project, 'clone', 'requested', f'from {row["project"]}')
    sealed = backups.agent_credentials(executor, repository, row['server'], job)
    queued = executor.store.enqueue(actor, row['server'], project, 'provision',
                                    {'manifest': manifest, 'instance': instance, 'gate': False, 'sample_data': False, 'clone': True,
                                     'restore': sealed, 'restore_snapshot': points[0]['snapshot']},
                                    f'Development copy of {row["project"]}', job)
    if queued is None:
        raise ControlError('Another job is active for this project')
    with executor.store.connection(write=True) as db:
        mark(db, clone_id, 'provision', 'running', 'Restoring the copy on ' + row['server'])
    return {'instance': clone_id, 'job': job}


def archive(executor, actor, request):
    """Stop the application and show a paused notice; data and volumes stay. Production needs a recent recovery point."""
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged', 'suspended'))
    if str(request.get('confirmation', '')).strip() != f'ARCHIVE {row["project"]}':
        raise ControlError(f'Type ARCHIVE {row["project"]} to archive')
    if row['kind'] == 'production':
        points = backups.recovery_points(executor, row['server'], row['project'])
        if not points or points[0]['created'] < now() - 86400:
            raise ControlError('Take a backup first: production is archived only with a recovery point from the last 24 hours')
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'suspend', {}, 'Archiving', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        spec = {**row['spec'], 'before_archive': row['status']}
        db.execute('UPDATE instances SET spec=? WHERE id=?', (json.dumps(spec), row['id']))
        history(db, row['id'], 'archive', actor, 'Archived; data kept', job)
    return {'job': job}


GONE = ('deleted', 'retired', 'replaced')


def delete_app(executor, actor, request):
    """Remove an application from its server for good: containers, volumes, network, route and files. Typed.

    Backups stay and expire under their retention, so a deleted application can still be restored elsewhere. Production
    needs a recovery point from the last 24 hours, as archiving does. The server's own policy must allow teardown: that
    is the server owner's local approval, not something the controller can grant."""
    row = lifecycle.instance_row(executor, text(request, 'instance', 16, True))
    if row['status'] in GONE:
        raise ControlError(f'This application is already {row["status"]}')
    if row['kind'] == 'production':
        points = backups.recovery_points(executor, row['server'], row['project'])
        if not points or points[0]['created'] < now() - 86400:
            raise ControlError('Take a backup first: production is deleted only with a recovery point from the last 24 hours')
    if str(request.get('confirmation', '')).strip() != f'DELETE {row["project"]}':
        raise ControlError(f'Type DELETE {row["project"]} to delete')
    try:
        executor.permitted(row['project'], 'teardown', row['server'])
    except ControlError:
        raise ControlError('This server’s agent policy does not allow deleting applications. Add teardown to its package '
                           'actions on the server, or archive the application instead.') from None
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'teardown', {}, 'Deleting', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE instances SET job=?, updated=? WHERE id=?', (job, now(), row['id']))
        history(db, row['id'], 'delete', actor, 'Deleted: containers, volumes, route and files removed; backups kept', job)
    return {'job': job, 'instance': row['id']}


def unarchive(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('archived',))
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'resume', {}, 'Restoring from the archive', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'unarchive', actor, 'Unarchived', job)
    return {'job': job}


def go_live(executor, actor, request):
    """A production application deployed staged: turn on email, background jobs and webhooks. Typed, with a recovery point first."""
    row = managed(executor, text(request, 'instance', 16, True), ('staged',))
    released(row)
    if row['spec'].get('promotion'):
        raise ControlError('This CRM came from a demo: go live from its promotion, which also retires the demo')
    if str(request.get('confirmation', '')).strip() != f'GO LIVE {row["project"]}':
        raise ControlError(f'Type GO LIVE {row["project"]} to go live')
    manifest = lifecycle.template(executor, row['template'], row['version'])
    missing = [entry.get('label', name) for name, entry in manifest['env'].items()
               if entry.get('supply') and entry.get('required') and name not in row['spec'].get('secrets_set', [])]
    if missing:
        raise ControlError('Set these first: ' + ', '.join(missing))
    job = secrets.token_hex(16)
    if executor.store.enqueue(actor, row['server'], row['project'], 'go-live', {}, 'Going live', job) is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'go-live', actor, 'Email, background jobs and webhooks enabled', job)
    return {'job': job}


def check_health(executor, actor, request):
    row = managed(executor, text(request, 'instance', 16, True), ('active', 'staged'))
    if row['spec'].get('repository') and not row['spec'].get('production_release'):
        raise ControlError('Use the authenticated staging URL to verify an existing repository deployment')
    job = executor.store.enqueue(actor, row['server'], row['project'], 'health-check', {}, 'Checking HTTPS and health')
    if job is None:
        raise ControlError('Another job is active for this application')
    with executor.store.connection(write=True) as db:
        history(db, row['id'], 'health', actor, 'Health check', job)
    return {'job': job}


# Views ------------------------------------------------------------------------------------------------------

def summarize(row):
    spec = json.loads(row['spec'])
    return {key: row[key] for key in ('id', 'customer', 'server', 'project', 'kind', 'template', 'version', 'status', 'created', 'updated')} | {
        'hostnames': json.loads(row['hostnames']), 'category': spec.get('category', 'crm'),
        'name': row['project'].removeprefix('dev-') if spec.get('repository') else ''}


def apps_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [summarize(dict(row)) for row in db.execute(
            "SELECT * FROM instances WHERE status NOT IN ('retired', 'replaced', 'deleted') ORDER BY updated DESC LIMIT 200")]
        names = {row['id']: row['company'] for row in db.execute('SELECT id, company FROM customers')}
        latest = {}
        for row in db.execute("SELECT instance, kind, status, steps, updated FROM deployments ORDER BY created"):
            latest[row['instance']] = {'kind': row['kind'], 'status': row['status'], 'updated': row['updated']}
        health = {}
        for row in db.execute("SELECT instance, status, steps FROM deployments WHERE kind IN ('deploy', 'health') ORDER BY created"):
            steps = json.loads(row['steps'])
            https = next((step for step in steps if step['key'] in ('https', 'run')), {})
            if https.get('status') in ('done', 'failed'):
                health[row['instance']] = 'healthy' if https['status'] == 'done' else 'unhealthy'
    for row in rows:
        row['company'] = names.get(row['customer'], 'Vlyntro')
        row['latest'] = latest.get(row['id'])
        row['health'] = health.get(row['id'], 'unknown')
    with executor.store.connection() as db:
        sources = [{key: item[key] for key in ('id', 'owner', 'repo', 'ref', 'path', 'name', 'version', 'revision', 'checked', 'detail')}
                   for item in db.execute('SELECT * FROM package_sources ORDER BY created')]
        zones = [{key: item[key] for key in ('id', 'zone', 'status', 'checked')} for item in db.execute('SELECT * FROM dns_zones')]
    templates = lifecycle.templates(executor)
    for item in templates:
        manifest = lifecycle.template(executor, item['name'], item['version'])
        item['category'] = category(manifest)
        item['database'] = bool(manifest.get('database'))
    labels = {item['host']: item['label'] for item in executor.fleet.servers()}
    with executor.store.connection() as db:
        recent = [dict(item) for item in db.execute(
            "SELECT d.id, d.instance, d.kind, d.status, d.detail, d.created, i.customer, i.template, i.server FROM deployments d "
            "JOIN instances i ON i.id = d.instance ORDER BY d.created DESC LIMIT 60")]
    for item in recent:
        item['company'] = names.get(item['customer'], 'Vlyntro')
        item['server_label'] = labels.get(item['server'], item['server'])
    return {'apps': rows, 'sources': sources, 'zones': zones, 'templates': templates, 'servers': labels, 'recent': recent}


def app_view(executor, actor, operator, request):
    row = lifecycle.instance_row(executor, text(request, 'instance', 16, True))
    manifest = lifecycle.template(executor, row['template'], row['version'])
    with executor.store.connection() as db:
        deployments = [dict(item) for item in db.execute('SELECT * FROM deployments WHERE instance=? ORDER BY created DESC LIMIT 50',
                                                         (row['id'],))]
        company = (db.execute('SELECT company FROM customers WHERE id=?', (row['customer'],)).fetchone() or ['Vlyntro'])[0]
        clones = [dict(item) for item in db.execute("SELECT id, project, status FROM instances WHERE spec LIKE ?",
                                                    (f'%"cloned_from": "{row["id"]}"%',))]
        owned = {item['hostname'] for item in db.execute("SELECT hostname FROM application_dns WHERE instance=? AND record!=''",
                                                         (row['id'],))}
        credential = operator and db.execute("SELECT 1 FROM reveals WHERE instance=? AND purpose='login' AND expires>=?",
                                             (row['id'], now())).fetchone() is not None
    for item in deployments:
        item['steps'] = json.loads(item['steps'])
        if not operator:
            item['actor'] = ''
    declared = [{'name': name, 'label': entry.get('label', name), 'required': bool(entry.get('required')),
                 'set': name in row['spec'].get('secrets_set', [])}
                for name, entry in manifest['env'].items() if entry.get('supply')]
    points = backups.recovery_points(executor, row['server'], row['project'])
    policy = backups.policy_row(executor, row['server'], row['project'])
    initial = next((item for item in deployments if item['kind'] == 'deploy'), {})
    steps = {step['key']: step for step in initial.get('steps', [])}
    dns, https = steps.get('dns', {}), steps.get('https', {})
    repository = row['spec'].get('repository')
    releases = sorted(({**item, 'current': revision == row['version']}
                       for revision, item in row['spec'].get('releases', {}).items()), key=lambda item: -item.get('run', 0))
    domains = []
    for role, hostname in row['hostnames'].items():
        resolution = dns.get('checks', {}).get(hostname, {})
        probe = https.get('checks', {}).get(hostname, {})
        resolved = resolution.get('ready') is True or dns.get('status') == 'done'
        certificate = probe.get('certificate', '')
        ready = resolved and https.get('status') == 'done' and row['status'] in ('active', 'staged')
        domains.append({'host': hostname, 'kind': ('Production' if row['spec'].get('production_release') else 'Automatic staging')
                        if repository and role == 'app' else 'Custom',
                        'dns': 'Verified' if resolved else 'Action required' if dns.get('status') == 'failed' else
                               'Record created' if hostname in owned else 'Pending' if dns else 'Unverified',
                        'ssl': {'public': 'Public certificate', 'internal': 'Internal certificate', 'invalid': 'Invalid',
                                'unreachable': 'Unreachable'}.get(certificate, 'Pending' if https else 'Unverified'),
                        'ready': ready})
    release_state = {}
    if row['spec'].get('production_release'):
        with executor.store.connection() as db:
            latest = db.execute('SELECT id, kind, revision, state FROM production_releases WHERE application=? '
                                'ORDER BY created DESC LIMIT 1', (row['id'],)).fetchone()
        point = row['spec'].get('release_points', {}).get(row['version'], '')
        release_state = {'production': True, 'history': row['spec'].get('production_history', []),
                         'latest': dict(latest) if latest else None,
                         'restore_point': point if point in {item['snapshot'] for item in points} else ''}
    return {'release_state': release_state,
            'app': {**{key: value for key, value in row.items() if key != 'spec'}, 'company': company,
                    'category': category(manifest), 'spec': {key: value for key, value in row['spec'].items() if key in (
                        'deploy', 'cloned_from', 'branding', 'modules', 'promotion')}},
            'title': manifest['title'], 'database': manifest.get('database', {}).get('engine', '') if manifest.get('database') else '',
            'versions': [] if repository else versions(executor, row['template']), 'deployments': deployments, 'secrets': declared,
            'repository': repository, 'releases': releases if repository else [],
            'data': appspec.summary(manifest) if repository else {},
            'framework': repositories.FRAMEWORKS.get((repository or {}).get('framework', 'nextjs'), {}).get('label', '') if repository else '',
            'domains': domains, 'credential_available': credential,
            'deletable': operator and row['status'] not in GONE and 'teardown' in executor.remote_actions(row['server'], row['project']),
            'server_label': next((item['label'] for item in executor.fleet.servers() if item['host'] == row['server']), row['server']),
            'backups': {'points': len(points), 'latest': points[0]['created'] if points else 0,
                        'every': policy['every'] if policy else 0}, 'clones': clones}


def install(executor, state_dir):
    executor.views.update(apps=apps_view, app=app_view, repository_review=repository_review_view)
    executor.operator_routes.update({
        'source-connect': connect_source, 'source-refresh': refresh_source, 'zone-connect': connect_zone, 'app-deploy': deploy,
        'app-secrets': set_secrets, 'app-update': lambda executor, actor, request: update(executor, actor, request),
        'app-rollback': rollback, 'app-db-rotate': rotate_database, 'app-clone': clone, 'app-archive': archive, 'app-unarchive': unarchive, 'app-delete': delete_app, 'app-health': check_health,
        'app-go-live': go_live, 'repository-review': review_repository, 'repository-deploy': deploy_repository,
        'repository-update': update_repository})
    for action in ('configure', 'upgrade'):
        executor.job_actions.setdefault(action, {'timeout': 1800})
    executor.job_actions.setdefault('health-check', {'timeout': 180})
    executor.fleet.completions['upgrade'] = upgraded
    executor.fleet.observers.append(finished)
    executor.pumps.append(pump)
