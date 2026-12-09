"""Fixed Docker operations for the separate executor."""
import hashlib
import json
import os
import re
import selectors
import shutil
import subprocess
import time
from pathlib import Path

from control import ControlError

NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}')
CONTAINER = re.compile(r'[a-f0-9]{64}')
PROTECTED = {'caddy', 'summitcrm', 'vlyntro-crm', 'vlyntro-deploy-preview', 'vlyntro-deploy-access'}
PINNED_IMAGE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}')
MAX_BACKUP = 128 * 1024 * 1024
MAX_BACKUP_REPOSITORY = 1024 ** 3
SAFE_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
# Resolved once from a fixed search path: the binary never depends on an environment a caller supplies.
DOCKER = shutil.which('docker', path=SAFE_PATH) or '/usr/bin/docker'
# The daemon is fixed too, never DOCKER_HOST or a CLI context. Acceptance tests on a rootless worker repoint it.
DOCKER_SOCKET = 'unix:///var/run/docker.sock'
# Names that change how the Docker CLI process itself behaves. Callers (and package manifests) may not set them.
RESERVED_ENV = {'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'PWD', 'OLDPWD', 'TMPDIR', 'TMP', 'TEMP', 'IFS', 'ENV',
                'BASH_ENV', 'CDPATH', 'LANG', 'LANGUAGE', 'TZ', 'TERM', 'NO_PROXY', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                'SSL_CERT_FILE', 'SSL_CERT_DIR', 'GODEBUG', 'GOMAXPROCS', 'GOGC', 'GOMEMLIMIT', 'GOTRACEBACK', 'GOENV',
                'GOFLAGS', 'GOROOT', 'GOPATH'}
RESERVED_PREFIXES = ('LC_', 'LD_', 'DOCKER_', 'COMPOSE_', 'BUILDKIT_', 'BUILDX_', 'XDG_', 'OTEL_')


def reserved_env(name):
    name = str(name).upper()
    return name in RESERVED_ENV or name.startswith(RESERVED_PREFIXES)


def docker(*args, timeout=8, output=None, limit=1024 * 1024, logs=False, input=None, extra_env=None):
    """Cap both stdout size and total command duration. Never return CLI errors.

    ``input`` (bytes, or an open file passed straight through as stdin) feeds the
    command. ``extra_env`` is visible only to this process, so secrets passed with
    ``compose run -e NAME`` never appear in argv. The CLI never inherits this
    process's environment: it would carry the agent's own credentials into
    Compose interpolation.
    """
    env = {'PATH': SAFE_PATH, 'LC_ALL': 'C'}
    if os.environ.get('HOME'):
        env['HOME'] = os.environ['HOME']  # The CLI's registry credentials live here.
    for name, value in (extra_env or {}).items():
        if reserved_env(name) or not isinstance(value, str):
            raise ControlError(f'{name} cannot be passed to a container')
        env[name] = value
    streamed = input is not None and hasattr(input, 'fileno')
    with subprocess.Popen((DOCKER, '--host', DOCKER_SOCKET, *args), env=env,
                          stdin=input if streamed else subprocess.PIPE if input is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT if logs else subprocess.DEVNULL) as child:
        if input is not None and not streamed:
            try:
                child.stdin.write(input)
            finally:
                child.stdin.close()
        chunks = []
        remaining = limit
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                while True:
                    if not ready.select(max(0, deadline - time.monotonic())):
                        raise ControlError('Docker command timed out')
                    chunk = os.read(child.stdout.fileno(), min(65536, remaining + 1))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ControlError('Docker response exceeds the size limit')
                    if output is None:
                        chunks.append(chunk)
                    else:
                        output.write(chunk)
            if child.wait(max(0.1, deadline - time.monotonic())):
                raise ControlError('Docker command failed')
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ControlError('Docker command failed or timed out') from error
        finally:
            if child.poll() is None:
                child.kill()
    return b''.join(chunks)


class OutcomeUnknown(ControlError):
    """A mutating Docker request might have partially completed."""


def mutate(*args, timeout):
    try:
        docker(*args, timeout=timeout)
    except ControlError as error:
        raise OutcomeUnknown('Docker could not confirm the change. Inspect the service before retrying.') from error


def projects():
    return {row['Name']: row['ConfigFiles'].split(',') for row in
            json.loads(docker('compose', 'ls', '--all', '--format', 'json'))}


def command_prefix(project, paths):
    command = ['compose', '--project-name', project, '--project-directory', str(Path(paths[0]).parent)]
    for path in paths:
        command.extend(('--file', path))
    return command


def configuration(project, paths):
    return docker(*command_prefix(project, paths), 'config', '--format', 'json')


# Keys Deploy writes into its managed override files. They are excluded from the
# v2 fingerprint so approved resource or release changes do not void approval.
MANAGED_KEYS = ('cpus', 'cpu_shares', 'mem_limit', 'mem_reservation', 'pids_limit')


def managed_fingerprint(raw, policy):
    document = json.loads(raw)
    release_services = set(policy.get('release_services', []))
    for name, service in (document.get('services') or {}).items():
        for key in MANAGED_KEYS:
            service.pop(key, None)
        if isinstance(service.get('deploy'), dict):
            # Compose adds empty sections such as placement once any deploy key exists.
            deploy = {key: value for key, value in service['deploy'].items()
                      if key != 'resources' and value not in ({}, [], None)}
            if deploy:
                service['deploy'] = deploy
            else:
                service.pop('deploy')
        if name in release_services:
            service.pop('image', None)
    encoded = json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def fingerprint_matches(raw, policy):
    if policy.get('compose_fingerprint'):
        return managed_fingerprint(raw, policy) == policy['compose_fingerprint']
    return hashlib.sha256(raw).hexdigest() == policy.get('compose_sha256')


def compose_profile(project, policy, environments=('development',), protected=PROTECTED):
    if project in protected or policy.get('environment') not in environments:
        raise ControlError('This project is protected')
    paths = projects().get(project)
    if (not paths or paths != policy.get('files') or len(paths) > 6
            or any(not Path(path).is_absolute() or str(Path(path).resolve()) != path for path in paths)):
        raise ControlError('Discovered Compose files do not match the approved project')
    raw = configuration(project, paths)
    if not fingerprint_matches(raw, policy):
        raise ControlError('Compose configuration changed. Review and reapprove it.')
    service = policy['service']
    profile = json.loads(raw)['services'].get(service, {})
    if not profile:
        raise ControlError('Approved service is missing from Compose')
    return paths, profile


def container_id(project, service):
    query = docker('container', 'ls', '--all', '--quiet', '--no-trunc',
                   '--filter', f'label=com.docker.compose.project={project}',
                   '--filter', f'label=com.docker.compose.service={service}',
                   '--filter', 'label=com.docker.compose.oneoff=False')
    ids = query.decode().splitlines()
    if len(ids) != 1 or not CONTAINER.fullmatch(ids[0]):
        raise ControlError('Expected one existing Compose service container')
    return ids[0]


def inspect_container(container):
    template = '[{{json .State.Status}},{{json .Config.Image}},{{json .Image}},{{json .Mounts}}]'
    return json.loads(docker('container', 'inspect', '--format', template, container))


def restart_policy(profile):
    # Archiving keeps the original container and volumes. Reboot must preserve its stopped state.
    if profile.get('restart', 'no') not in ('no', 'unless-stopped'):
        raise ControlError('Archive and stop require a restart policy that respects a manual stop')


def actions_for(project, rule):
    if project in PROTECTED or rule.get('environment') != 'development':
        return []
    return [action for action in rule.get('actions', []) if action in
            ('start', 'stop', 'restart', 'redeploy', 'backup', 'archive', 'restore')]


def checked_policy(path):
    policy = json.loads(Path(path).read_text())
    rules = policy.get('projects', {})
    if len(rules) > 50:
        raise ValueError('Too many project policies')
    for name, rule in rules.items():
        if not NAME.fullmatch(name) or not NAME.fullmatch(rule['service']):
            raise ValueError('Invalid project or service name')
        if 'database_service' in rule and not NAME.fullmatch(rule['database_service']):
            raise ValueError('Invalid database service name')
        if any(not NAME.fullmatch(volume) for volume in rule.get('volumes', [])):
            raise ValueError('Invalid named volume')
    return rules


SENSITIVE_LINE = re.compile(r'(?i)authorization|password|passwd|secret|token|cookie|api[-_ ]?key|private key|://[^/\s]+@')
# Credentials that are recognisable without a keyword nearby: JWTs, GitHub, Anthropic, OpenAI, Stripe, Slack, AWS keys.
BARE_SECRET = re.compile(r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}'
                         r'|\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}|\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}|\bxox[abprs]-[A-Za-z0-9-]{10,}'
                         r'|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b')


def redact_logs(data):
    """The last 80 lines with keyword lines, recognisable credentials and whole PEM blocks removed."""
    lines, block = [], False
    for line in data.decode('utf-8', 'replace').splitlines()[-400:]:
        line = re.sub(r'[\x00-\x1f\x7f]', '', line)
        if '-----BEGIN' in line:
            block = True
        if block:
            if '-----END' in line:
                block = False
            if lines and lines[-1] == '[sensitive block omitted]':
                continue
            line = '[sensitive block omitted]'
        elif SENSITIVE_LINE.search(line):
            line = '[sensitive line omitted]'
        else:
            line = BARE_SECRET.sub('[redacted]', line)
        lines.append(line[:700])
    return '\n'.join(lines[-80:])


def service_logs(project, rule, service=None):
    """Recent lines of the rule's public service, or of another service the same local rule lists (a worker, the
    database). Nothing outside the project's own services can be named."""
    if not rule.get('logs') or project in ('caddy', 'vlyntro-deploy-preview', 'vlyntro-deploy-access'):
        raise ControlError('Logs have not been approved for this service')
    service = service or rule['service']
    if service != rule['service'] and service not in (rule.get('services') or []):
        raise ControlError('This service is not part of the project')
    return redact_logs(docker('container', 'logs', '--tail', '80', '--timestamps',
                              container_id(project, service), limit=64 * 1024, logs=True))


def prove_archive(backup_root, receipt):
    uid = receipt.get('backup', '')
    if not re.fullmatch('[a-f0-9]{32}', uid):
        raise ControlError('Archive backup is unavailable')
    directory = Path(backup_root, uid)
    manifest = json.loads((directory / 'manifest.json').read_text())
    if manifest['project'] != receipt['project'] or not manifest['files']:
        raise ControlError('Archive backup does not match the project')
    for filename, expected in manifest['files'].items():
        if not re.fullmatch(r'(?:database\.dump|volume-[A-Za-z0-9_.-]+\.tar)', filename):
            raise ControlError('Invalid backup manifest')
        with (directory / filename).open('rb') as stream:
            if file_digest(stream) != expected['sha256']:
                raise ControlError('Archive backup checksum failed')


def file_digest(stream):
    digest = hashlib.sha256()
    while block := stream.read(64 * 1024):
        digest.update(block)
    return digest.hexdigest()


def snapshot(project, rule, mounts, root, job):
    if not rule.get('database_service') and not rule.get('volumes'):
        raise ControlError('Configure a PostgreSQL service or named volumes first')
    if shutil.disk_usage(root).free < 1024 ** 3:
        raise ControlError('At least 1 GiB free disk space is required')
    existing = sum(item.stat().st_size for directory in Path(root).iterdir()
                   if directory.is_dir() and re.fullmatch('[a-f0-9]{32}', directory.name)
                   for item in directory.iterdir() if item.is_file())
    if existing + MAX_BACKUP > MAX_BACKUP_REPOSITORY:
        raise ControlError('Backup storage limit reached. Export and review retained backups.')
    args = {}
    for name in rule.get('volumes', []):
        mount = next((item for item in mounts if item['Type'] == 'volume' and item['Name'] == name), None)
        label = '[{{json .Driver}},{{json (index .Labels "com.docker.compose.project")}},{{json .Options}}]'
        driver, owner, volume_options = json.loads(docker('volume', 'inspect', '--format', label, name))
        holders = docker('container', 'ls', '--quiet', '--filter', f'volume={name}').strip()
        if not mount or driver != 'local' or owner != project or volume_options or holders:
            raise ControlError('Storage backup needs an idle, project-owned local volume')
        image = rule.get('archive_image', '')
        if not PINNED_IMAGE.fullmatch(image):
            raise ControlError('Storage backup requires a reviewed local archive image')
        args['volume-' + name + '.tar'] = (
            'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
            '--cap-drop', 'ALL', '--cap-add', 'DAC_OVERRIDE',
            '--security-opt', 'no-new-privileges', '--memory', '64m', '--cpus', '0.25',
            '--pids-limit', '16', '--mount', f'type=volume,src={name},dst=/source,readonly,volume-nocopy',
            '--entrypoint', '/bin/busybox', image, 'timeout', '50', '/bin/busybox', 'tar', '-C', '/source', '-cf', '-', '.',
        )
    if rule.get('database_service'):
        db = container_id(project, rule['database_service'])
        state, image, _, _ = inspect_container(db)
        if state != 'running' or not re.fullmatch(r'(?:docker\.io/library/|library/)?postgres:17(?:[-.\w]+)?(?:@sha256:[a-f0-9]{64})?', image):
            raise ControlError('Backup requires the approved PostgreSQL 17 service to be running')
        args['database.dump'] = ('exec', db, 'sh', '-ceu',
                                 'exec pg_dump -Fc --lock-wait-timeout=5s -U "$POSTGRES_USER" -d "$POSTGRES_DB"')
    temporary = Path(root, '.' + job)
    target = Path(root, job)
    temporary.mkdir(mode=0o700)
    try:
        files = {}
        remaining = MAX_BACKUP
        for filename, command in args.items():
            with (temporary / filename).open('x+b') as stream:
                docker(*command, timeout=60, limit=remaining, output=stream)
                size = stream.tell()
                if not size:
                    raise ControlError('Backup produced an empty file')
                remaining -= size
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                if filename == 'database.dump':
                    if stream.read(5) != b'PGDMP':
                        raise ControlError('PostgreSQL backup has an unexpected format')
                    stream.seek(0)
                files[filename] = {'sha256': file_digest(stream), 'bytes': size}
        manifest = {'project': project, 'files': files, 'created': time.time()}
        with (temporary / 'manifest.json').open('x') as stream:
            json.dump(manifest, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.rename(target)
        return job
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def execute(project, rule, action, job, root, archive=None, environments=('development',), protected=PROTECTED):
    paths, profile = compose_profile(project, rule, environments, protected)
    service = rule['service']
    container = container_id(project, service)
    state, _, image_id, mounts = inspect_container(container)
    if archive and action != 'restore':
        raise ControlError('Restore the archived service before requesting another action')
    if action in ('stop', 'archive'):
        restart_policy(profile)
    if action == 'restore':
        if not archive or archive['container'] != container or state != 'exited':
            raise ControlError('Archive no longer matches the stopped service')
        prove_archive(root, archive)
        mutate('container', 'start', container, timeout=35)
        return {}
    if action == 'redeploy':
        image = profile.get('image', '')
        if not PINNED_IMAGE.fullmatch(image):
            raise ControlError('Redeploy requires a reviewed image digest and a local image')
        docker('image', 'inspect', '--format', '{{.Id}}', image)
        mutate(*command_prefix(project, paths), 'up', '--detach', '--no-deps', '--no-build', '--pull', 'never',
               '--force-recreate', '--wait', '--wait-timeout', '35', '--', service, timeout=60)
        return {'previous_image': image_id, 'image': image}
    if action in ('start', 'stop', 'restart'):
        mutate('container', action, container, timeout=35)
        return {}
    stopped = action == 'archive' and state == 'running'
    if stopped:
        mutate('container', 'stop', container, timeout=35)
    try:
        if action == 'archive' and state not in ('running', 'exited'):
            raise ControlError('Only an existing running or stopped service can be archived')
        backup = snapshot(project, rule, mounts, root, job)
    except Exception:
        if stopped:
            try:
                mutate('container', 'start', container, timeout=35)
            except ControlError as error:
                raise OutcomeUnknown('Archive failed and the service could not be restarted. Check it manually.') from error
        raise
    return {'backup': backup, **({'container': container} if action == 'archive' else {})}
