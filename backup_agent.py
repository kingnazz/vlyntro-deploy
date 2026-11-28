"""Agent side of offsite backups: recovery points in each customer's own restic repository.

Credentials arrive sealed with every job and exist on disk only inside a short-lived 0700 workspace.
Restic runs in a digest-pinned container: volumes are mounted read-only for backups, the root
filesystem is read-only, and only the capabilities each step needs are granted. The repository
endpoint must be listed in this server's root-owned policy, so a compromised controller cannot send a
customer's data anywhere else.

A recovery point holds the database as a custom-format pg_dump with exact row counts taken from the dump
itself, the instance's configuration and secrets (so encrypted application data stays readable), and
its named volumes. Restore tests load it into a database with no network and compare every count.
"""
import json
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

import instances
import package
import runtime
from control import ControlError

KINDS = ('scheduled', 'manual', 'pre-deploy', 'pre-migration', 'pre-restore', 'pre-delete')
META_FILES = ('package.json', 'instance.json', 'generated.json', 'supplied.json', 'gate.json', 'app.env', 'db.env',
              'compose.yaml', 'compose.resources.yaml')
# Restores and recoveries name an explicit recovery point the controller recorded: "latest" would be
# whatever a compromised server appended last.
SNAPSHOT = re.compile(r'[a-f0-9]{64}')
ACCOUNT = re.compile(r'[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])')
# DAC_READ_SEARCH: restic runs as root in the container and must read the agent's 0600 files and volumes.
RESTIC_FLAGS = ('--rm', '--read-only', '--tmpfs', '/tmp', '--cap-drop', 'ALL', '--cap-add', 'DAC_READ_SEARCH',
                '--security-opt', 'no-new-privileges', '--memory', '1g', '--pids-limit', '256', '--pull', 'never')
RESTORE_CAPS = ('--cap-add', 'CHOWN', '--cap-add', 'FOWNER', '--cap-add', 'DAC_OVERRIDE')
COUNT_TABLES = ("SELECT coalesce(json_object_agg(table_schema || '.' || table_name, (xpath('/row/c/text()', "
                "query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]"
                "::text::bigint), '{}') FROM information_schema.tables WHERE table_type = 'BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema')")
UNLIMITED = 1 << 42
SECRETS_ROOT = '/dev/shm'


def check_section(policy):
    """Validate the optional ``backup`` policy section (called from agent.load_policy)."""
    section = policy.get('backup')
    if section is None:
        return
    if not isinstance(section, dict):
        raise ValueError('backup must be an object')
    if not runtime.PINNED_IMAGE.fullmatch(str(section.get('restic_image', ''))):
        raise ValueError('backup.restic_image must be pinned by digest')
    endpoints = section.get('endpoints')
    if not endpoints or not all(isinstance(item, str) and re.fullmatch(r'https?://[a-z0-9.-]+(?::\d{1,5})?', item)
                                for item in endpoints):
        raise ValueError('backup.endpoints must list the allowed repository origins, such as https://nas.example.ts.net:8000')
    if not runtime.NAME.fullmatch(str(section.setdefault('network', 'bridge'))):
        raise ValueError('backup.network must be a Docker network name')


def settings(agent):
    section = agent.policy().get('backup')
    if not section:
        raise ControlError('Offsite backups are not enabled in this server’s local policy')
    return section


def credentials(agent, command, section, field='repository'):
    """Open and check repository credentials. The URL is parsed the way restic parses it (Go net/url), so
    no fragment, query or escape can make the checked host differ from the host restic connects to."""
    value = instances.opened(agent, command['args'].get(field), {'job': command['job'], 'purpose': 'repository'})
    repository, password = value.get('repository', ''), value.get('password', '')
    if not isinstance(repository, str) or not repository.startswith('rest:') or any(c in repository for c in '?#%\\ \t\r\n'):
        raise ControlError('The repository credentials are not valid')
    parts = urllib.parse.urlsplit(repository[len('rest:'):])
    try:
        port = parts.port
    except ValueError as error:
        raise ControlError('The repository credentials are not valid') from error
    user = parts.username or ''
    if (parts.scheme not in ('http', 'https') or not parts.hostname or not ACCOUNT.fullmatch(user)
            or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', parts.password or '') or parts.path.rstrip('/') != f'/{user}/repo'
            or not isinstance(password, str) or not 16 <= len(password) <= 256):
        raise ControlError('The repository credentials are not valid')
    origin = f'{parts.scheme}://{parts.hostname}' + (f':{port}' if port else '')
    if origin not in section['endpoints']:
        raise ControlError('This repository endpoint is not allowed by the server’s local policy')
    return repository, password


def sweep(agent):
    """Remove workspaces a crash, kill or power loss left behind: they hold credentials and plaintext dumps."""
    for folder in list(Path(agent.work_dir).glob('backup-*')) + list(Path(SECRETS_ROOT).glob('vlyntro-backup-*')):
        shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def workspace(agent, repository, password):
    """A 0700 folder for one job. Credentials go to memory-backed storage when the host has it."""
    root = Path(tempfile.mkdtemp(prefix='backup-', dir=agent.work_dir))
    secrets_dir = Path(tempfile.mkdtemp(prefix='vlyntro-backup-', dir=SECRETS_ROOT)) if Path(SECRETS_ROOT).is_dir() else root / 'secrets'
    try:
        root.chmod(0o700)
        for name in ('payload/meta', 'payload/database', 'restore'):
            (root / name).mkdir(parents=True, mode=0o700)
        secrets_dir.mkdir(mode=0o700, exist_ok=True)
        secrets_dir.chmod(0o700)
        (root / 'secrets').exists() or (root / 'secrets').symlink_to(secrets_dir)
        for name, value in (('repository', repository), ('password', password)):
            instances.write(secrets_dir / name, value + '\n', 0o600)
        yield root
    finally:
        shutil.rmtree(secrets_dir, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


def ensure_image(image):
    try:
        runtime.docker('image', 'inspect', image, timeout=30)
    except ControlError:
        runtime.mutate('pull', image, timeout=900)


def restic(section, root, args, mounts=(), caps=(), timeout=3600, output=None):
    """Run restic in its container. Its own error line is reported (restic masks passwords in URLs)."""
    name = f'vlyntro-restic-{secrets.token_hex(6)}'
    command = [runtime.DOCKER, '--host', runtime.DOCKER_SOCKET, 'run', '--name', name, *RESTIC_FLAGS, *caps,
               '--network', section['network'], '--mount', f'type=bind,src={(root / "secrets").resolve()},dst=/run/vlyntro,readonly']
    for mount in mounts:
        command += ['--mount', mount]
    command += [section['restic_image'], '--repository-file', '/run/vlyntro/repository', '--password-file',
                '/run/vlyntro/password', '--no-cache', *args]
    with tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(command, stdout=output if output is not None else subprocess.PIPE, stderr=errors,
                                    timeout=timeout, env={'PATH': runtime.SAFE_PATH, 'LC_ALL': 'C'})
        except subprocess.TimeoutExpired as error:
            raise ControlError('restic did not finish in time') from error
        finally:
            # A killed client leaves the container running with the credentials mounted; remove it.
            subprocess.run([runtime.DOCKER, '--host', runtime.DOCKER_SOCKET, 'rm', '--force', '--volumes', name],
                           capture_output=True, timeout=60, env={'PATH': runtime.SAFE_PATH})
        if result.returncode:
            errors.seek(0)
            lines = [line for line in errors.read()[-4096:].decode('utf-8', 'replace').splitlines() if line.strip()]
            raise ControlError('restic failed: ' + (lines[-1][:240] if lines else f'exit {result.returncode}'))
    return result.stdout if output is None else b''


def summary(raw):
    for line in reversed(raw.decode('utf-8', 'replace').splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get('message_type') == 'summary':
            return data
    raise ControlError('Restic did not report a summary')


class CopyCounter:
    """Rows per table in a ``pg_restore --data-only`` stream: COPY text format writes one row per line."""

    HEADER = re.compile(rb'^COPY (.+?) (?:\(|FROM stdin)')

    def __init__(self):
        self.counts, self.table, self.pending = {}, None, b''

    def write(self, chunk):
        lines = (self.pending + chunk).split(b'\n')
        self.pending = lines.pop()
        for line in lines:
            if self.table is None:
                match = self.HEADER.match(line)
                if match:
                    self.table = match.group(1).decode('utf-8', 'replace').replace('"', '')
                    self.counts.setdefault(self.table, 0)
            elif line == b'\\.':
                self.table = None
            else:
                self.counts[self.table] += 1


def compose_exec(section, project, *args, **options):
    return runtime.docker(*runtime.command_prefix(project, instances.files(section, project)), 'exec', '-T', *args, **options)


def dump_database(section, project, manifest, folder):
    """Custom-format dump plus exact row counts read back from that same dump."""
    database = manifest['database']
    dump = folder / 'database.dump'
    with open(dump, 'wb') as stream:
        compose_exec(section, project, 'db', 'pg_dump', '--format=custom', '--no-owner', '-U', database['user'],
                     '-d', database['name'], timeout=3600, output=stream, limit=UNLIMITED)
    counter = CopyCounter()
    with open(dump, 'rb') as stream:
        compose_exec(section, project, 'db', 'pg_restore', '--data-only', '-f', '-', input=stream, timeout=3600,
                     output=counter, limit=UNLIMITED)
    instances.write(folder / 'counts.json', json.dumps(counter.counts, sort_keys=True), 0o600)
    return counter.counts


def volumes(manifest):
    """Persistent volumes worth protecting: caches and the transient transfer volume are left out."""
    return [name for name, spec in manifest.get('volumes', {}).items()
            if name != 'vlyntro-transfer' and spec.get('class') != 'cache']


def take(agent, command, kind, field='repository'):
    """Create one recovery point for a packaged instance and return what the controller records."""
    if kind not in KINDS:
        raise ControlError('Unknown recovery point kind')
    section = settings(agent)
    packages = agent.policy()['packages']
    project = command['project']
    directory, manifest, _, _ = instances.load(packages, project)
    repository, password = credentials(agent, command, section, field)
    ensure_image(section['restic_image'])
    started = time.monotonic()
    with workspace(agent, repository, password) as root:
        for name in META_FILES:
            if (directory / name).exists():
                shutil.copy2(directory / name, root / 'payload' / 'meta' / name)
        counts = dump_database(packages, project, manifest, root / 'payload' / 'database') if manifest.get('database') else {}
        mounts = [f'type=bind,src={root / "payload" / "meta"},dst=/backup/meta,readonly',
                  f'type=bind,src={root / "payload" / "database"},dst=/backup/database,readonly']
        mounts += [f'type=volume,src={instances.volume_name(project, manifest, name)},dst=/backup/volumes/{name},readonly'
                   for name in volumes(manifest)]
        raw = restic(section, root, ['backup', '/backup', '--host', project, '--tag', 'vlyntro', '--tag', f'kind:{kind}',
                                     '--tag', f'job:{command["job"]}', '--quiet', '--json'],
                     mounts)
        result = summary(raw)
    return {'snapshot': result['snapshot_id'], 'kind': kind, 'files': result.get('total_files_processed', 0),
            'bytes': result.get('total_bytes_processed', 0), 'added': result.get('data_added_packed', result.get('data_added', 0)),
            'seconds': round(time.monotonic() - started, 1), 'tables': len(counts), 'rows': sum(counts.values()),
            'detail': f'Recovery point {result["snapshot_id"][:8]} ({kind})'}


def snapshot_of(command, field='snapshot'):
    value = str(command['args'].get(field, ''))
    if not SNAPSHOT.fullmatch(value):
        raise ControlError('Name the recovery point to use by its full ID')
    return value


def backup_action(agent, command, rule):
    return take(agent, command, command['args'].get('kind', 'manual'))


def psql(packages, project, database, sql, name='postgres', timeout=300):
    return compose_exec(packages, project, 'db', 'psql', '-X', '-A', '-t', '-v', 'ON_ERROR_STOP=1', '-U', database['user'],
                        '-d', name, input=sql.encode(), timeout=timeout).decode().strip()


def table_counts(packages, project, database, name):
    return json.loads(psql(packages, project, database, COUNT_TABLES, name, timeout=600) or '{}')


def restore_database(section, packages, project, manifest, root, snapshot, name=None):
    """Load a recovery point's dump into database ``name`` (created empty) and prove every table's row count.

    Raises before anything else uses the database when the restore is incomplete.
    """
    database = manifest['database']
    name = name or database['name']
    dump, counts = root / 'restore' / 'database.dump', root / 'restore' / 'counts.json'
    for target, path in ((dump, '/backup/database/database.dump'), (counts, '/backup/database/counts.json')):
        with open(target, 'wb') as stream:
            restic(section, root, ['dump', snapshot, path], output=stream)
    psql(packages, project, database, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);\n'
                                      f'CREATE DATABASE "{name}" OWNER "{database["user"]}";\n')
    with open(dump, 'rb') as stream:
        compose_exec(packages, project, 'db', 'pg_restore', '--exit-on-error', '--no-owner', '-U', database['user'],
                     '-d', name, input=stream, timeout=3600)
    expected, actual = json.loads(counts.read_text()), table_counts(packages, project, database, name)
    mismatched = sorted(table for table, count in expected.items() if actual.get(table) != count)
    if mismatched:
        raise ControlError('The recovery point did not restore completely: ' + ', '.join(mismatched[:5]))
    return actual


def restore_volumes(section, project, manifest, root, snapshot, names=None):
    """Restore each volume of a recovery point into ``names[volume]`` (default: the live volume), reading it back."""
    restored = {}
    for volume in volumes(manifest):
        target = (names or {}).get(volume) or instances.volume_name(project, manifest, volume)
        try:
            runtime.docker('volume', 'inspect', target, timeout=30)
        except ControlError:
            labels = (['--label', f'vlyntro.restore-of={project}'] if names else
                      # Created with Compose's labels, so Compose adopts it and teardown removes it.
                      ['--label', f'com.docker.compose.project={project}', '--label', f'com.docker.compose.volume={volume}'])
            runtime.mutate('volume', 'create', *labels, target, timeout=30)
        # snapshot:path restores that subtree straight into the mounted volume; --delete only touches /target, and
        # --verify reads every restored file back and checks it against the snapshot.
        restic(section, root, ['restore', f'{snapshot}:/backup/volumes/{volume}', '--target', '/target', '--delete', '--verify'],
               [f'type=volume,src={target},dst=/target'], RESTORE_CAPS)
        restored[volume] = target
    return restored


# Digest of a volume's tree: every path, then every file's content. Paths, not owners: restic restores both.
DIGEST = 'cd /v && { find . | sort; find . -type f -exec sha256sum {} + | sort; } | sha256sum | cut -c1-64'


def helper(packages, mounts, script, timeout=1800):
    args = []
    for source, target, mode in mounts:
        args += ['--mount', f'type=volume,src={source},dst={target}' + (',readonly' if mode == 'ro' else '')]
    return runtime.docker('run', *instances.HELPER_FLAGS, *args, '--entrypoint', '/bin/sh', instances.helper_image(packages),
                          '-c', script, timeout=timeout).decode().strip()


def volume_digest(packages, name):
    return helper(packages, [(name, '/v', 'ro')], DIGEST, timeout=900)


def copy_volume(packages, source, target):
    """Replace target's contents with source's, keeping owners and modes."""
    helper(packages, [(source, '/from', 'ro'), (target, '/to', 'rw')],
           'find /to -mindepth 1 -delete && cp -a /from/. /to/')


def singletons_running(packages, project, manifest):
    names = [name for name, service in manifest['services'].items() if service.get('singleton')]
    label = f'label=com.docker.compose.project={project}'
    return [name for name in names if runtime.docker('ps', '--quiet', '--filter', label, '--filter',
                                                     f'label=com.docker.compose.service={name}', timeout=30).strip()]


def outbound_suppressed(packages, project, manifest):
    """True when the running instance cannot deliver anything: every running application container has the
    package's kill switch set to its disabled value, and no singleton (scheduler, mailer, worker) runs."""
    switch = manifest.get('outbound') or {}
    if switch:
        disabled = f'{switch["env"]}={switch.get("disabled", "disabled")}'
        label = f'label=com.docker.compose.project={project}'
        for name in manifest['services']:
            for container in runtime.docker('ps', '--quiet', '--filter', label, '--filter',
                                            f'label=com.docker.compose.service={name}', timeout=30).decode().split():
                env = json.loads(runtime.docker('inspect', '--format', '{{json .Config.Env}}', container, timeout=30) or b'[]')
                if disabled not in env:
                    return False
    return not singletons_running(packages, project, manifest)


def rename_outcome(packages, project, database, before, after):
    """Decide from pg_database whether a two-name rename transaction committed, never from the client's exit.

    ``before`` are the names that exist only if it did not commit, ``after`` those that exist only if it did. psql
    can fail after the server committed (the exec session dies, the client times out), so its error alone says
    nothing. Returns 'committed', 'not committed' or 'unknown'.
    """
    names = sorted({*before, *after})
    try:
        found = set(psql(packages, project, database,
                         'SELECT datname FROM pg_database WHERE datname IN (' + ', '.join(f"'{name}'" for name in names) + ');',
                         timeout=60).split())
    except ControlError:
        return 'unknown'
    if set(after) <= found and not (set(before) - set(after)) & found:
        return 'committed'
    if set(before) <= found and not (set(after) - set(before)) & found:
        return 'not committed'
    return 'unknown'


def restore_action(agent, command, rule):
    """Replace an instance's data with a recovery point without risking the live copy.

    1. Stage: restore beside the live data while the application keeps running. The database goes into a new
       database and is checked table by table against the counts recorded at backup time; volumes go into new
       volumes and are read back against the snapshot. A failure here changes nothing live.
    2. Swap: stop the application and render it staged (outbound off, singletons stopped). In one transaction the
       live database is renamed aside and the staged one takes its name; each volume is copied aside and replaced
       from its staged copy, checked by digest.
    3. Start staged and prove outbound delivery is suppressed. Going live again is a separate, approved go-live.
    Any failure in 2-3 rolls back: volumes and database names are put back and checked against the digests and
    counts taken before the swap, the original activation is rendered again and the application started.
    """
    section, packages = settings(agent), agent.policy()['packages']
    project, snapshot = command['project'], snapshot_of(command)
    if not command['args'].get('recovery_point'):
        raise ControlError('A restore first takes a pre-restore recovery point; this request did not include one')
    directory, manifest, instance, generated = instances.load(packages, project)
    repository, password = credentials(agent, command, section)
    ensure_image(section['restic_image'])
    tag = command['job'][:8]
    database = manifest.get('database')
    live_name = database['name'] if database else None
    staging_name, previous_name = (f'{live_name[:40]}_restore_{tag}', f'{live_name[:40]}_pre_{tag}') if database else (None, None)
    live_volumes = {volume: instances.volume_name(project, manifest, volume) for volume in volumes(manifest)}
    staged = {volume: f'{name}-restore-{tag}' for volume, name in live_volumes.items()}
    previous = {volume: f'{name}-pre-{tag}' for volume, name in live_volumes.items()}

    def discard(names, databases=()):
        for name in names:
            subprocess.run([runtime.DOCKER, '--host', runtime.DOCKER_SOCKET, 'volume', 'rm', '--force', name],
                           capture_output=True, timeout=60, env={'PATH': runtime.SAFE_PATH})
        for name in databases:
            try:
                psql(packages, project, database, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);')
            except ControlError:
                pass

    # 1. Stage beside the live data.
    with workspace(agent, repository, password) as root:
        try:
            if database:
                restored = restore_database(section, packages, project, manifest, root, snapshot, staging_name)
            restore_volumes(section, project, manifest, root, snapshot, staged)
        except Exception:
            discard(staged.values(), [staging_name] if database else [])
            raise
    targets = {volume: volume_digest(packages, name) for volume, name in staged.items()}

    # 2. Swap. Production comes back staged; a demo's outbound is always off and it cannot go live.
    #
    # A fail-closed state machine. recovery.json is written before anything live changes and only removed once the
    # instance is proven to be in a known state: the restored one (success) or exactly the original (verified
    # rollback). Anything else leaves the application stopped, every copy kept and the project blocked, across agent
    # restarts, until an operator clears it. Nothing is started before the data it will run on has been verified.
    app = list(manifest['services'])
    done = {'database': False, 'volumes': []}
    after = instance if instance['profile'] == 'demo' else {**instance, 'outbound': 'disabled', 'activation': 'staged'}
    staged_instance = package.check_instance(manifest, after)
    record = {'state': 'in progress', 'action': 'restore', 'job': command['job'], 'snapshot': snapshot,
              'databases': {'live': live_name, 'restored': staging_name, 'previous': previous_name} if database else {},
              'volumes': {'live': live_volumes, 'restored': staged, 'previous': previous}}
    instances.set_recovery(packages, project, record)
    expected = {}
    try:
        instances.stop_application(packages, project, manifest)
        # Measured once nothing writes any more, so the rollback can prove it put back exactly this.
        expected = {'counts': table_counts(packages, project, database, live_name) if database else {},
                    'digests': {volume: volume_digest(packages, name) for volume, name in live_volumes.items()},
                    'original_oid': database_oid(packages, project, database, live_name) if database else '',
                    'restored_oid': database_oid(packages, project, database, staging_name) if database else ''}
        instances.set_recovery(packages, project, {**record, 'expected': expected})
        instances.render_files(agent, packages, project, manifest, staged_instance, generated)
        if database:
            try:
                psql(packages, project, database,
                     f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('{live_name}', '{staging_name}') "
                     f"AND pid <> pg_backend_pid();\nBEGIN;\nALTER DATABASE \"{live_name}\" RENAME TO \"{previous_name}\";\n"
                     f"ALTER DATABASE \"{staging_name}\" RENAME TO \"{live_name}\";\nCOMMIT;\n")
            except ControlError as error:
                outcome = rename_outcome(packages, project, database, [live_name, staging_name], [live_name, previous_name])
                if outcome == 'committed':
                    done['database'] = True  # The swap happened: the rollback must rename it back and prove it.
                elif outcome == 'unknown':
                    raise Blocked(f'the database swap may or may not have committed ({error})') from error
                raise
            done['database'] = True
            # Identity, not just counts: the database now under the live name must be the one restored and verified.
            if database_oid(packages, project, database, live_name) != expected['restored_oid']:
                raise ControlError('the database under the live name is not the restored copy')
        for volume, name in live_volumes.items():
            runtime.mutate('volume', 'create', '--label', f'vlyntro.restore-of={project}', previous[volume], timeout=30)
            copy_volume(packages, name, previous[volume])
            done['volumes'].append(volume)
            copy_volume(packages, staged[volume], name)
            if volume_digest(packages, name) != targets[volume]:
                raise ControlError(f'The restored {volume} volume does not match the recovery point')
        instances.start(packages, project, manifest)
        if not outbound_suppressed(packages, project, manifest):
            raise ControlError('Outbound delivery could not be confirmed off after the restore')
    except Blocked as error:
        fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected, [str(error)], error)
    except Exception as error:
        rollback(agent, packages, project, manifest, instance, staged_instance, generated, database, live_name, previous_name,
                 staging_name, live_volumes, previous, staged, done, record, expected, error, discard)
    instances.clear_recovery(packages, project)
    instances.remember(agent, project, manifest, staged_instance, instances.fingerprint(packages, project, manifest))
    # Keep this restore's previous copies for rollback; drop the staged copies and older restores' leftovers.
    old = [name for name in runtime.docker('volume', 'ls', '--quiet', '--filter', f'label=vlyntro.restore-of={project}',
                                           timeout=30).decode().split() if name not in previous.values()]
    stale = []
    if database:
        stale = [name for name in psql(packages, project, database,
                                       f"SELECT datname FROM pg_database WHERE datname LIKE '{live_name[:40].replace('_', chr(92) + '_')}\\_pre\\_%' "
                                       f"AND datname <> '{previous_name}';").splitlines() if name]
    discard(old, stale)
    kept = ', '.join(([f'database {previous_name}'] if database else []) + [f'volume {name}' for name in previous.values()])
    return {'snapshot': snapshot, 'activation': staged_instance.get('activation', 'active'), 'outbound': 'disabled', 'tables': len(restored) if database else 0,
            'rows': sum(restored.values()) if database else 0, 'previous': kept,
            'detail': f'Restored recovery point {snapshot[:8]} and verified it; '
                      + ('started staged with outbound delivery off. Go live to resume delivery. '
                         if staged_instance.get('activation') == 'staged' else 'restarted with outbound delivery off. ')
                      + f'Previous data kept: {kept or "none"}'}


class Blocked(ControlError):
    """The instance's state cannot be proven: stop, keep everything, block the project."""


def database_oid(packages, project, database, name):
    """A database's identity. Renames keep it; a different database with the same name never has it."""
    return psql(packages, project, database, f"SELECT oid FROM pg_database WHERE datname = '{name}';", timeout=60)


def verify_original(packages, project, manifest, database, live_name, live_volumes, expected):
    """Everything that must hold before the original configuration may run again. Returns the problems found."""
    problems = []
    if database:
        try:
            if database_oid(packages, project, database, live_name) != expected.get('original_oid'):
                problems.append(f'the database named {live_name} is not the original')
            elif table_counts(packages, project, database, live_name) != expected.get('counts'):
                problems.append('the database row counts differ from before the restore')
        except ControlError:
            problems.append('the database could not be checked')
    for volume, name in live_volumes.items():
        try:
            if volume_digest(packages, name) != expected.get('digests', {}).get(volume):
                problems.append(f'the {volume} volume differs from before the restore')
        except ControlError:
            problems.append(f'the {volume} volume could not be checked')
    return problems


def fail_closed(agent, packages, project, manifest, safe_instance, generated, record, expected, problems, error):
    """Stop the application, make sure it stays without outbound delivery, keep every copy and block the project."""
    try:
        instances.stop_application(packages, project, manifest)
    except ControlError as stop:
        problems.append(f'the application could not be shown stopped ({stop})')
    try:
        # Written, not started: if anyone starts it by hand, outbound delivery and singletons stay off.
        instances.render_files(agent, packages, project, manifest, safe_instance, generated)
    except (ControlError, OSError):
        problems.append('the safe configuration could not be written')
    instances.set_recovery(packages, project, {**record, 'state': 'blocked', 'expected': expected, 'problems': problems,
                                               'reason': '; '.join(problems)[:300], 'cause': str(error)[:300]})
    raise runtime.OutcomeUnknown(f'The restore failed ({error}) and the original state could not be proven: ' + '; '.join(problems)
                                 + '. The application is stopped, every database copy and volume is kept and the project is '
                                 'blocked until an operator clears it.') from error


def rollback(agent, packages, project, manifest, instance, staged_instance, generated, database, live_name, previous_name,
             staging_name, live_volumes, previous, staged, done, record, expected, error, discard):
    """Put the original data back, prove it, and only then restart with the original configuration.

    Order: stop and prove stopped; put volumes back; rename the database back (judged from pg_database); verify the
    original database identity, its row counts and every volume digest; render the original configuration; start;
    and if the start fails, stop again and prove it. The first step that fails ends in fail_closed: nothing starts.
    """
    failed_name = f'{live_name[:40]}_failed_{staging_name[-8:]}' if database else None
    if not expected:
        # The swap never began (the application could not be stopped or measured): the original data was never touched.
        problems = []
        if not done['database'] and not done['volumes']:
            try:
                instances.render_files(agent, packages, project, manifest, instance, generated)
                instances.start(packages, project, manifest)
            except ControlError as start:
                fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected,
                            [f'restarting the untouched application ({start})'], error)
            instances.clear_recovery(packages, project)
            discard(staged.values(), [staging_name] if database else [])
            raise ControlError(f'The restore failed before anything was swapped; the data is as it was. Cause: {error}')
        fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected, problems, error)
    problems = []
    try:
        instances.stop_application(packages, project, manifest)
    except ControlError as stop:
        fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected,
                    [f'the application could not be stopped for the rollback ({stop})'], error)
    for volume in done['volumes']:
        try:
            copy_volume(packages, previous[volume], live_volumes[volume])
        except ControlError as copy:
            fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected,
                        [f'copying the {volume} volume back failed ({copy})'], error)
    if done['database']:
        try:
            psql(packages, project, database,
                 f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('{live_name}', '{previous_name}') "
                 f"AND pid <> pg_backend_pid();\nBEGIN;\nALTER DATABASE \"{live_name}\" RENAME TO \"{failed_name}\";\n"
                 f"ALTER DATABASE \"{previous_name}\" RENAME TO \"{live_name}\";\nCOMMIT;\n")
        except ControlError as rename:
            # Judged from pg_database: the client can fail after the rename committed, and the server can abort it.
            if rename_outcome(packages, project, database, [live_name, previous_name], [live_name, failed_name]) != 'committed':
                fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected,
                            [f'renaming the original database back did not happen ({rename})'], error)
    problems = verify_original(packages, project, manifest, database, live_name, live_volumes, expected)
    if problems:
        fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected, problems, error)
    # Verified: the original data is back. Only now the original configuration is written and started.
    try:
        instances.render_files(agent, packages, project, manifest, instance, generated)
        instances.start(packages, project, manifest)
    except ControlError as start:
        # A partial start: stop whatever came up, prove it, and block.
        fail_closed(agent, packages, project, manifest, staged_instance, generated, record, expected,
                    [f'restarting the application failed after the data was verified ({start})'], error)
    instances.clear_recovery(packages, project)
    discard([*staged.values(), *previous.values()], [failed_name] if done['database'] else [staging_name] if database else [])
    raise ControlError(f'The restore failed and was rolled back; the data is as it was before (identity, row counts and checksums verified). Cause: {error}')


def wait_for_database(container, user, name, attempts=90):
    for _ in range(attempts):
        try:
            # TCP, not the socket: the image's init server answers on the socket before the database exists.
            runtime.docker('exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', user, '-d', name, timeout=10)
            return
        except ControlError:
            time.sleep(1)
    raise ControlError('The test database did not start')


def restore_test_action(agent, command, rule):
    """Restore into an isolated, disposable environment and prove the data is complete."""
    section, packages = settings(agent), agent.policy()['packages']
    project, snapshot = command['project'], snapshot_of(command)
    _, manifest, _, _ = instances.load(packages, project)
    repository, password = credentials(agent, command, section)
    ensure_image(section['restic_image'])
    started, checks = time.monotonic(), []
    with workspace(agent, repository, password) as root:
        target = root / 'restore'
        # restic dump writes through stdout, so every restored file belongs to the agent, not the container's root.
        present = []
        for name in ('generated.json', 'instance.json', 'package.json'):
            try:
                with open(target / name, 'wb') as stream:
                    restic(section, root, ['dump', snapshot, f'/backup/meta/{name}'], output=stream)
                present.append(name)
            except ControlError:
                pass
        checks.append({'check': 'configuration and secrets restored', 'ok': len(present) == 3, 'detail': ', '.join(present)})
        for volume in volumes(manifest):
            # Docker allocates an anonymous volume for this job. --verify reads the restored bytes back
            # and restic checks them against the snapshot. Removing the helper also removes its volume.
            restic(section, root, ['restore', f'{snapshot}:/backup/volumes/{volume}', '--target', '/verify',
                                   '--verify', '--quiet'], ['type=volume,dst=/verify'], RESTORE_CAPS)
            checks.append({'check': 'volume restored and verified', 'ok': True, 'detail': volume})
        tables = rows = 0
        if manifest.get('database'):
            for name in ('counts.json', 'database.dump'):
                with open(target / name, 'wb') as stream:
                    restic(section, root, ['dump', snapshot, f'/backup/database/{name}'], output=stream)
            expected = json.loads((target / 'counts.json').read_text())
            actual = disposable_restore(manifest, target / 'database.dump', command['job'])
            mismatched = sorted(name for name, count in expected.items() if actual.get(name) != count)
            tables, rows = len(actual), sum(actual.values())
            checks.append({'check': 'database restores into an isolated server', 'ok': True, 'detail': f'{tables} tables'})
            checks.append({'check': 'row counts match the recovery point', 'ok': not mismatched,
                           'detail': f'{rows} rows' if not mismatched else 'Different: ' + ', '.join(mismatched[:5])})
    passed = all(item['ok'] for item in checks)
    result = {'snapshot': snapshot, 'checks': checks, 'passed': passed, 'tables': tables, 'rows': rows,
              'seconds': round(time.monotonic() - started, 1),
              'detail': f'Restore test {"passed" if passed else "failed"}: {sum(item["ok"] for item in checks)} of {len(checks)} checks'}
    if not passed:
        raise ControlError(result['detail'] + '. ' + '; '.join(item['check'] for item in checks if not item['ok']))
    return result


def disposable_restore(manifest, dump, job):
    database = manifest['database']
    name = f'vlyntro-restore-test-{job[:12]}'
    runtime.mutate('run', '--detach', '--rm', '--name', name, '--network', 'none', '--pull', 'never', '--memory', '768m',
                   '--pids-limit', '256', '--security-opt', 'no-new-privileges', '--label', 'vlyntro.restore-test=true',
                   '--mount', 'type=volume,dst=/var/lib/postgresql/data', '-e', f'POSTGRES_USER={database["user"]}',
                   '-e', f'POSTGRES_DB={database["name"]}', '-e', f'POSTGRES_PASSWORD={secrets.token_hex(16)}',
                   database['image'], timeout=120)
    try:
        wait_for_database(name, database['user'], database['name'])
        with open(dump, 'rb') as stream:
            runtime.docker('exec', '-i', name, 'pg_restore', '--exit-on-error', '--no-owner', '-U', database['user'],
                           '-d', database['name'], input=stream, timeout=3600)
        raw = runtime.docker('exec', name, 'psql', '-X', '-A', '-t', '-v', 'ON_ERROR_STOP=1', '-U', database['user'],
                             '-d', database['name'], '-c', COUNT_TABLES, timeout=600)
        return json.loads(raw.decode().strip() or '{}')
    finally:
        subprocess.run([runtime.DOCKER, '--host', runtime.DOCKER_SOCKET, 'rm', '--force', '--volumes', name],
                       capture_output=True, timeout=60, env={'PATH': runtime.SAFE_PATH})


def fetch_meta(agent, command, field='restore'):
    """Configuration files from a recovery point, for provisioning a replacement server."""
    section = settings(agent)
    repository, password = credentials(agent, command, section, field)
    snapshot = snapshot_of(command, field + '_snapshot')
    ensure_image(section['restic_image'])
    files = {}
    with workspace(agent, repository, password) as root:
        for name in ('generated.json', 'supplied.json', 'gate.json'):
            try:
                files[name] = json.loads(restic(section, root, ['dump', snapshot, f'/backup/meta/{name}']).decode())
            except (ControlError, ValueError):
                if name == 'generated.json':
                    raise ControlError('The recovery point has no generated secrets; it cannot rebuild this instance')
    return files, snapshot


def restore_into_new(agent, command, packages, project, manifest, field='restore'):
    """After provisioning from a recovery point: load the database and volumes before the application starts."""
    section = settings(agent)
    repository, password = credentials(agent, command, section, field)
    snapshot = snapshot_of(command, field + '_snapshot')
    with workspace(agent, repository, password) as root:
        if manifest.get('database'):
            restore_database(section, packages, project, manifest, root, snapshot)
        restore_volumes(section, project, manifest, root, snapshot)


ACTIONS = {'backup-offsite': backup_action, 'restore-offsite': restore_action, 'restore-test': restore_test_action}
# Actions that first take a recovery point when the controller attaches repository credentials to them.
PRE_ACTION_KINDS = {'go-live': 'pre-deploy', 'resources': 'pre-deploy', 'route': 'pre-deploy', 'job': 'pre-migration',
                    'upgrade': 'pre-deploy', 'configure': 'pre-deploy',
                    'transfer-in': 'pre-migration', 'teardown': 'pre-delete', 'restore-offsite': 'pre-restore'}
