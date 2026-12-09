"""Bounded GitHub metadata and immutable releases for repository deployments."""
import base64
import hashlib
import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import appspec
import package
import providers
from control import ControlError

GITHUB = 'https://api.github.com'
# Each framework has its own release artifact, so evidence from one publisher can never be read as another's.
# The dependency is read from package.json at the reviewed commit and must match the administrator's policy.
FRAMEWORKS = {
    'nextjs': {'artifact': 'vlyntro-nextjs-release', 'dependencies': ('next',), 'label': 'Next.js', 'runtime_env': True},
    'node': {'artifact': 'vlyntro-node-release', 'dependencies': ('express', 'fastify', 'hono', 'koa'), 'start': True,
             'label': 'Node.js server', 'runtime_env': True},
    'static': {'artifact': 'vlyntro-static-release', 'dependencies': ('vite',), 'label': 'Static site (Vite)', 'runtime_env': False},
}
# Recognised servers Deploy does not build. NestJS lists Express only through its own platform package.
UNSUPPORTED_SERVERS = ('@nestjs/core',)
ARTIFACT = FRAMEWORKS['nextjs']['artifact']
# Values inlined into the browser bundle at build time. They belong in the Mac Studio build, never in Deploy.
BUILD_TIME_ENV = ('NEXT_PUBLIC_', 'VITE_')
MAX_ENV = 40
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
ROOT = re.compile(r'(?:[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*)?')
WORKFLOW = re.compile(r'\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml')
MAX_FILE = 128 * 1024
MAX_ARCHIVE = 256 * 1024
REVIEW_LIFETIME = 900


def administered(repository):
    """The administrator's entry for a repository in the controller environment, unvalidated, or None."""
    try:
        entries = json.loads(os.environ.get('VLYNTRO_REPOSITORY_POLICY') or '{}')
    except ValueError:
        return None
    return entries.get(repository.lower()) if isinstance(entries, dict) else None


def policy(repository, approved=None):
    """The trusted builder for a repository. The administrator's environment entry wins; otherwise an operator's
    approval made through Connect GitHub (``approved``). GitHub form fields never choose the trusted builder."""
    entry = administered(repository)
    return validate(approved if entry is None else entry)


def validate(entry):
    try:
        if (not isinstance(entry, dict) or
                not WORKFLOW.fullmatch(entry['workflow']) or not SHA.fullmatch(entry['blob']) or
                not package.DIGEST_IMAGE.fullmatch(entry['image'] + '@sha256:' + '0' * 64) or
                not all(isinstance(entry[key], str) and entry[key] for key in ('branch', 'job', 'runner', 'label')) or
                type(entry['repository_id']) is not int or entry['repository_id'] <= 0 or
                entry.get('framework', 'nextjs') not in FRAMEWORKS):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ControlError('This repository has no approved Mac Studio release workflow') from None
    return {**entry, 'framework': entry.get('framework', 'nextjs')}


def framework_of(metadata):
    """The first profile whose dependency package.json names, in FRAMEWORKS order. Next.js wins over everything: a Next.js
    app may use Express or Vite for tooling. A Node.js server (Express, Fastify, Hono or Koa) needs a start script, the
    command its image runs, and then wins over Vite, which such a server may use to build its pages. NestJS is not built."""
    try:
        dependencies = {**metadata.get('dependencies', {}), **metadata.get('devDependencies', {})}
        scripts = metadata.get('scripts', {})
        start = scripts.get('start') if isinstance(scripts, dict) else None
    except (TypeError, AttributeError) as error:
        raise ControlError('The application root needs a valid package.json') from error
    unsupported = any(isinstance(dependencies.get(name), str) for name in UNSUPPORTED_SERVERS)
    for name, entry in FRAMEWORKS.items():
        if entry.get('start') and (unsupported or not isinstance(start, str) or not start.strip()):
            continue
        if any(isinstance(dependencies.get(dependency), str) for dependency in entry['dependencies']):
            return name
    raise ControlError('This repository deployment supports Next.js apps, Node.js servers (Express, Fastify, Hono or Koa '
                       'with a start script) and static Vite sites')


def package_name(repository):
    return 'repo-' + hashlib.sha256(repository.lower().encode()).hexdigest()[:24]


def policy_digest(trusted):
    return hashlib.sha256(json.dumps(trusted, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def file_content(payload):
    if (not isinstance(payload, dict) or payload.get('type') != 'file' or payload.get('encoding') != 'base64'
            or not isinstance(payload.get('content'), str) or len(payload['content']) > MAX_FILE * 2
            or 'target' in payload or 'submodule_git_url' in payload):
        raise ControlError('Expected a repository file smaller than 128 KiB')
    try:
        raw = base64.b64decode(''.join(payload['content'].split()), validate=True)
    except ValueError as error:
        raise ControlError('GitHub returned unreadable file metadata') from error
    if len(raw) > MAX_FILE:
        raise ControlError('Repository metadata exceeds 128 KiB')
    return raw


def download(path, token):
    """GitHub returns a short-lived archive URL. Follow it once, without credentials."""
    opener = urllib.request.build_opener(providers._NoRedirect())
    request = urllib.request.Request(GITHUB + path, headers={
        'User-Agent': 'vlyntro-deploy', **({'Authorization': 'Bearer ' + token} if token else {})})
    try:
        try:
            with opener.open(request, timeout=15):
                raise ControlError('Expected an archive redirect from GitHub')
        except urllib.error.HTTPError as redirect:
            with redirect:
                target = urllib.parse.urlsplit(redirect.headers.get('Location', ''))
                hostname = target.hostname or ''
                if (redirect.code != 302 or target.scheme != 'https' or target.username or target.password
                        or target.port not in (None, 443) or not
                        (hostname.endswith('.blob.core.windows.net') or hostname.endswith('.actions.githubusercontent.com'))):
                    raise ControlError('GitHub did not return a recognized artifact download URL') from None
        with opener.open(target.geturl(), timeout=15) as response:
            return response.read(MAX_ARCHIVE + 1)
    except (OSError, ValueError):
        raise ControlError('Could not download the GitHub release artifact') from None


def read_artifact(raw, expected):
    if len(raw) > MAX_ARCHIVE or 'sha256:' + hashlib.sha256(raw).hexdigest() != expected:
        raise ControlError('Release archive digest did not match GitHub')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) != 1 or members[0].filename != 'release.json' or members[0].file_size > MAX_FILE:
                raise ValueError
            result = json.loads(archive.read(members[0]))
            if not isinstance(result, dict):
                raise ValueError
            return result
    except (ValueError, RuntimeError, OSError, NotImplementedError, zipfile.BadZipFile) as error:
        raise ControlError('Expected a bounded release.json in the GitHub artifact') from error


def inspect(get, fetch, repository, branch, root, trusted):
    """Look up the current branch and accept only the artifact of its exact successful CI run."""
    base = '/repos/' + repository
    branch_data = get(f'{base}/branches/{urllib.parse.quote(branch, safe="")}')
    sha = (branch_data.get('commit') or {}).get('sha', '')
    if not SHA.fullmatch(str(sha)):
        raise ControlError('GitHub did not return a branch commit')
    contents = f'{base}/contents/'
    relative = f'{root}/package.json' if root else 'package.json'
    try:
        metadata = json.loads(file_content(get(contents + relative, {'ref': sha})))
    except ValueError as error:
        raise ControlError('The application root needs a valid package.json') from error
    if not isinstance(metadata, dict):
        raise ControlError('The application root needs a valid package.json')
    framework = framework_of(metadata)
    if framework != trusted['framework']:
        raise ControlError(f'The approved workflow publishes {FRAMEWORKS[trusted["framework"]]["label"]}, '
                           f'but this directory is {FRAMEWORKS[framework]["label"]}')
    requirements = read_requirements(get, contents + (f'{root}/{appspec.FILE}' if root else appspec.FILE), sha)
    artifact_name = FRAMEWORKS[framework]['artifact']
    workflow = get(contents + trusted['workflow'], {'ref': sha})
    workflow_raw = file_content(workflow)
    blob = hashlib.sha1(f'blob {len(workflow_raw)}\0'.encode() + workflow_raw).hexdigest()
    if blob != trusted['blob']:
        raise ControlError('The GitHub release workflow differs from the approved version')

    filename = trusted['workflow'].rsplit('/', 1)[1]
    actions = f'{base}/actions'
    runs = get(f'{actions}/workflows/{filename}/runs',
               {'branch': branch, 'head_sha': sha, 'event': 'push', 'per_page': 20}).get('workflow_runs', [])
    run = next((item for item in runs if item.get('head_sha') == sha and item.get('head_branch') == branch
                and item.get('path') == trusted['workflow'] and item.get('event') == 'push'
                and (item.get('repository') or {}).get('id') == trusted['repository_id']
                and (item.get('head_repository') or {}).get('id') == trusted['repository_id']), None)
    if (not run or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or type(run.get('id')) is not int or run.get('run_attempt') != 1):
        raise ControlError('The current commit needs a successful first-attempt release run on the approved workflow')
    run_id = run['id']
    jobs = get(f'{actions}/runs/{run_id}/attempts/1/jobs', {'per_page': 100}).get('jobs', [])
    builders = [job for job in jobs if job.get('name') == trusted['job']]
    if len(builders) != 1:
        raise ControlError('The approved Mac Studio build job could not be verified')
    build = builders[0]
    if not (build.get('conclusion') == 'success' and build.get('head_sha') == sha and
            build.get('runner_name') == trusted['runner'] and trusted['label'] in (build.get('labels') or []) and
            type(build.get('id')) is int):
        raise ControlError('The release was not built by the approved Mac Studio runner')

    artifacts = get(f'{actions}/runs/{run_id}/artifacts', {'name': artifact_name, 'per_page': 20}).get('artifacts', [])
    if len(artifacts) != 1:
        raise ControlError(f'The successful run needs exactly one {FRAMEWORKS[framework]["label"]} release artifact')
    artifact = artifacts[0]
    archive_digest = artifact.get('digest', '')
    artifact_run = artifact.get('workflow_run') or {}
    if (artifact.get('name') != artifact_name or artifact.get('expired') is not False
            or type(artifact.get('id')) is not int or not DIGEST.fullmatch(str(archive_digest))
            or artifact_run.get('id') != run_id or artifact_run.get('head_sha') != sha
            or artifact_run.get('head_branch') != branch
            or artifact_run.get('repository_id') != trusted['repository_id']
            or artifact_run.get('head_repository_id') != trusted['repository_id']):
        raise ControlError('Release artifact does not belong to the approved workflow run')
    release = read_artifact(fetch(f'{actions}/artifacts/{artifact["id"]}/zip'), archive_digest)
    image = release.get('image')
    if (release.get('repository') != repository.lower() or release.get('commit') != sha
            or release.get('run') != run_id or release.get('platform') != 'linux/amd64'
            or release.get('root') != root or release.get('framework', 'nextjs') != framework or not isinstance(image, str)
            or not package.DIGEST_IMAGE.fullmatch(image) or image.split('@')[0] != trusted['image']):
        raise ControlError('Release does not match the reviewed source, application root or AMD64 image policy')
    manifest = release_manifest(repository, sha, image, release.get('manifest'), framework, requirements)
    return {'repository': repository.lower(), 'branch': branch, 'revision': sha, 'root': root, 'framework': framework,
            'run': run_id,
            'job': build['id'], 'artifact': artifact['id'], 'archive': archive_digest, 'image': image,
            'workflow_blob': blob, 'policy_digest': policy_digest(trusted),
            'manifest_digest': package.digest(manifest), 'manifest': manifest}


def read_requirements(get, path, sha):
    """vlyntro.json at the reviewed commit, parsed, or None when the repository has none (a stateless app)."""
    try:
        payload = get(path, {'ref': sha})
    except ControlError as error:
        if str(error).endswith('has no such resource, or the token cannot see it'):
            return None
        raise
    return appspec.parse(file_content(payload))


def runtime_env(env, framework):
    """Runtime variables a reviewed release may declare. Values never come from the release: the operator supplies
    them after deployment, sealed to the server. A static site has none; its configuration is built in."""
    if not env:
        return True
    if not FRAMEWORKS[framework]['runtime_env'] or len(env) > MAX_ENV:
        return False
    for name, entry in env.items():
        if name.startswith(BUILD_TIME_ENV) or set(entry) - {'supply', 'label', 'required', 'secret', 'profiles'}:
            return False
        if entry.get('supply') is not True or entry.get('profiles') != ['demo', 'production']:
            return False
    return True


def release_manifest(repository, sha, image, raw, framework='nextjs', requirements=None):
    """The release workflow publishes one stateless, read-only web process (Next.js, a Node.js server or a static site
    server). Phase 8 adds
    what vlyntro.json at the same commit declares (database, migration, worker, volumes, runtime names) and checks the
    result as a reviewed shape, the same check the agent repeats before it runs anything."""
    try:
        manifest = package.validate(raw)
    except (TypeError, ValueError, KeyError, AttributeError) as error:
        raise ControlError('Release manifest is invalid') from error
    service = manifest['services'].get('web', {})
    limits = service.get('resources', {}).get('demo', {})
    if (manifest['name'] != package_name(repository) or manifest['version'] != sha or manifest.get('category') != 'app'
            or manifest.get('source', {}).get('repository') != repository.lower()
            or manifest.get('source', {}).get('revision') != sha or manifest['images'] != {'web': image}
            or set(manifest['services']) != {'web'} or manifest['public'] != {
                'service': 'web', 'roles': ['app', 'custom'], 'primary': 'app'}
            or manifest.get('database') or manifest['volumes'] or manifest['jobs']
            or manifest['branding'] or manifest['modules'] or manifest['outbound'] or manifest['login']['mode'] != 'gate'
            or not service.get('read_only') or service.get('tmpfs')
            or not service.get('healthcheck') or service['healthcheck'][0] != 'CMD'
            or not all(limits.get(key) for key in ('mem_limit', 'cpus', 'pids_limit'))):
        raise ControlError('The release needs a stateless web package with a read-only root and CPU, memory and process limits')
    if not runtime_env(manifest['env'], framework):
        raise ControlError('Release variables must be operator-supplied runtime values. Static sites and NEXT_PUBLIC_ or '
                           'VITE_ values are configured in the Mac Studio build.')
    package.check_reviewed(manifest)
    return appspec.apply(manifest, requirements, framework)

