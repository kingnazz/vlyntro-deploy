"""Controller side of offsite backups: repositories, policies, recovery points, retention, monitoring,
restore tests, recovery onto a new server and the controller's own backup.

Trust layout (see docs/phase-4/architecture.md):
- Each protected instance has its own restic repository on the NAS, its own NAS account and its own
  repository password, generated here. Customer servers receive them sealed per job and can only append.
- Retention runs here, through the NAS maintenance listener, and forgets explicit snapshot IDs that this
  controller recorded from its own jobs. Snapshots it did not create are reported, never counted.
- Secrets are sealed to the controller's key and, when configured, escrowed to the offline recovery key.
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import backup_registrar
import lifecycle
import notify
import package
import schema
import vault
from control import ControlError

SETTINGS = 'backups.settings'
SECRETS = 'backups.secrets'
DEFAULTS = {
    'servers_url': '', 'maintenance_url': '', 'registrar_url': '', 'restic_image': '', 'network': 'bridge',
    'every': 86400, 'verify_every': 7 * 86400, 'retention': {'last': 3, 'daily': 14, 'weekly': 8, 'monthly': 12},
    'pre_keep_days': 30, 'manual_keep_days': 90, 'storage_warn': 0.8, 'demo_backups': False,
    'webhook_url': '', 'secondary': '', 'controller_every': 86400,
}
SECRET_NAMES = ('maintenance_password', 'webhook_secret', 'secondary_access_key', 'secondary_secret_key',
                'controller_user', 'controller_rest_password', 'controller_password')
URL = re.compile(r'https?://[a-z0-9.-]+(?::\d{1,5})?')
SECONDARY = re.compile(r's3:https?://[a-z0-9.-]+(?::\d{1,5})?/[a-z0-9.-]{3,63}(?:/[a-z0-9-]+)*')
REMOTE = {'backup-offsite': 3600, 'restore-test': 3600, 'restore-offsite': 3600}
CONTROLLER_JOBS = ('backup-setup', 'backup-maintenance', 'controller-backup', 'backup-replicate', 'backup-rotate', 'backup-adopt')
PROTECTED = ('go-live', 'resources', 'route', 'job', 'transfer-in', 'teardown', 'upgrade', 'configure')
CONTROLLER_PROJECT = 'vlyntro-deploy-controller'


def now():
    return int(time.time())


# Settings and sealed secrets ---------------------------------------------------------------------

def settings(executor):
    with executor.store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (SETTINGS,)).fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def configured(executor):
    values = settings(executor)
    return bool(values['servers_url'] and values['maintenance_url'] and values['registrar_url'] and values['restic_image'])


def recipients(executor):
    keys = [executor.fleet.identity.box_public]
    recovery = lifecycle.setting_recovery(executor)
    return keys + ([recovery] if recovery else [])


def seal(executor, value, purpose):
    blob = vault.seal_bytes(json.dumps(value).encode(), recipients(executor), {'backup': purpose})
    return base64.b64encode(blob).decode()


def unseal(executor, blob, purpose):
    plain, _ = vault.open_bytes(base64.b64decode(blob), executor.fleet.identity.box, context={'backup': purpose})
    return json.loads(plain)


def secret_values(executor):
    with executor.store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (SECRETS,)).fetchone()
    return unseal(executor, json.loads(row[0]), 'settings') if row else {}


def save_secret_values(executor, values):
    with executor.store.connection(write=True) as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (SECRETS, json.dumps(seal(executor, values, 'settings'))))


def notification_settings(executor):
    return {'webhook_url': settings(executor)['webhook_url'], 'webhook_secret': secret_values(executor).get('webhook_secret', '')}


def alert(executor, key, severity, summary, detail=''):
    return notify.notify(executor.store, notification_settings(executor), key, severity, summary, detail)


def token():
    return secrets.token_urlsafe(32)  # 43 URL-safe characters, as the registrar requires.


# Restic on the controller (maintenance, controller backup, secondary copies) ----------------------

def restic_binary():
    binary = os.environ.get('RESTIC_BINARY') or shutil.which('restic')
    if not binary:
        raise ControlError('restic is not installed on the controller')
    return binary


# Wait for another client's lock instead of failing: weekly prune and check hold the repository exclusively, and
# a backup or restore that starts meanwhile would otherwise fail at once.
RETRY_LOCK = ('--retry-lock', '10m')


def restic(repository, password, args, timeout=3600, extra_env=None, cwd=None):
    """Repository and passwords go through the environment, never argv."""
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': tempfile.gettempdir(), 'RESTIC_REPOSITORY': repository,
           'RESTIC_PASSWORD': password, **(extra_env or {})}
    try:
        result = subprocess.run([restic_binary(), '--no-cache', *RETRY_LOCK, *args], env=env, capture_output=True, timeout=timeout,
                                cwd=cwd)
    except subprocess.TimeoutExpired as error:
        raise ControlError('restic did not finish in time') from error
    if result.returncode:
        tail = result.stderr.decode('utf-8', 'replace').strip().splitlines()[-2:]
        raise ControlError('restic failed: ' + ' / '.join(tail)[:300])
    return result.stdout


def with_credentials(base, user, password, path):
    scheme, rest = base.split('://', 1)
    return f'rest:{scheme}://{user}:{password}@{rest}/{path}'


# NAS registrar ----------------------------------------------------------------------------------

REGISTRAR_LOCK = threading.Lock()


def registrar(executor, operation, **args):
    """One request at a time: the registrar requires strictly increasing sequence numbers."""
    url = settings(executor)['registrar_url'].rstrip('/') + '/v1/registrar'
    with REGISTRAR_LOCK:
        body = json.dumps(backup_registrar.sign_request(executor.fleet.identity, operation, args)).encode()
        request = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                reply = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                reply = json.load(error) if error.headers.get('Content-Type', '').startswith('application/json') else {}
            raise ControlError('The backup server refused the request: ' + str(reply.get('error', error.code)))
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise ControlError('The backup server is unreachable') from error
    return reply['result']


# Repositories -----------------------------------------------------------------------------------

def repository_row(executor, server, project):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM backup_repositories WHERE server=? AND project=?', (server, project)).fetchone()
    return dict(row) if row else None


def maintenance_url(executor, user, path='repo'):
    values = settings(executor)
    return with_credentials(values['maintenance_url'], 'maintenance', secret_values(executor)['maintenance_password'],
                            f'{user}/{path}')


def ensure_repository(executor, server, project, actor='system:backup'):
    """Create the NAS account and an initialised repository for one instance. Idempotent."""
    existing = repository_row(executor, server, project)
    if existing:
        return existing
    if not configured(executor):
        raise ControlError('Offsite backups are not configured; add the backup server in Settings')
    user = 'r-' + secrets.token_hex(6)  # Random: the NAS learns nothing about the customer from it.
    rest_password, password = token(), token()
    registrar(executor, 'ensure-user', user=user, password=rest_password)
    restic(maintenance_url(executor, user), password, ['init'], timeout=300)
    row = {'server': server, 'project': project, 'user': user, 'status': 'active', 'created': now()}
    with executor.store.connection(write=True) as db:
        db.execute('INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, escrow, status, created) '
                   'VALUES (?,?,?,?,?,?,?,?)',
                   (server, project, user, seal(executor, rest_password, 'rest:' + user), seal(executor, password, 'repo:' + user),
                    'recovery key' if lifecycle.setting_recovery(executor) else '', 'active', row['created']))
        lifecycle.audit(executor, db, actor, server, project, 'backup', 'repository created', f'NAS account {user}')
    return repository_row(executor, server, project)


def agent_section(executor):
    """The ``backup`` section of a server's local policy: the only endpoint its agent may send data to."""
    values = settings(executor)
    return {'restic_image': values['restic_image'], 'endpoints': [values['servers_url']], 'network': values['network']}


def passwords(executor, row):
    return unseal(executor, row['rest_secret'], 'rest:' + row['user']), unseal(executor, row['password_secret'], 'repo:' + row['user'])


def agent_credentials(executor, row, server, job):
    """What a customer server receives for one job: append-only URL and repository password, sealed to it."""
    rest_password, password = passwords(executor, row)
    value = {'repository': with_credentials(settings(executor)['servers_url'], row['user'], rest_password, f'{row["user"]}/repo'),
             'password': password}
    return lifecycle.seal_for(lifecycle.box_key(executor, server), value, job, 'repository')


# Policies ---------------------------------------------------------------------------------------

def ensure_policy(db, server, project, values, every=None, verify_every=None, retention=None):
    db.execute('INSERT OR IGNORE INTO backup_policies (server, project, schedule, retention, verify_every, enabled, updated, '
               'last_run, last_verify, every) VALUES (?,?,?,?,?,1,?,0,0,?)',
               (server, project, 'interval', json.dumps(retention or values['retention']),
                verify_every or values['verify_every'], now(), every or values['every']))


def policy_row(executor, server, project):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM backup_policies WHERE server=? AND project=?', (server, project)).fetchone()
    return dict(row) if row else None


# Retention --------------------------------------------------------------------------------------

def retention_plan(points, rules, pre_keep_days=30, manual_keep_days=90, at=None):
    """Decide which recovery points to keep, using only the controller's own records and clock.

    points: dicts with snapshot, created (controller time), origin and verify_status.
    Returns (keep, forget) as sets of snapshot IDs."""
    at = at if at is not None else now()
    ordered = sorted((p for p in points if p['snapshot']), key=lambda p: p['created'], reverse=True)
    keep = set()
    regular = [p for p in ordered if p['origin'] in ('scheduled', 'manual', 'controller')]
    keep.update(p['snapshot'] for p in regular[:max(1, int(rules.get('last', 3)))])
    buckets = (('daily', lambda t: t.strftime('%Y-%m-%d')), ('weekly', lambda t: '%d-%02d' % t.isocalendar()[:2]),
               ('monthly', lambda t: t.strftime('%Y-%m')))
    for name, bucket in buckets:
        seen = []
        for point in regular:
            key = bucket(dt.datetime.fromtimestamp(point['created'], dt.timezone.utc))
            if key not in seen:
                seen.append(key)
                if len(seen) <= int(rules.get(name, 0)):
                    keep.add(point['snapshot'])
    for point in ordered:
        if point['origin'].startswith('pre-') and at - point['created'] < pre_keep_days * 86400:
            keep.add(point['snapshot'])
        if point['origin'] == 'manual' and at - point['created'] < manual_keep_days * 86400:
            keep.add(point['snapshot'])
    verified = next((p for p in ordered if p.get('verify_status') == 'passed'), None)
    if verified:
        keep.add(verified['snapshot'])  # Always keep the newest point a restore test has proven.
    return keep, {p['snapshot'] for p in ordered} - keep


def recovery_points(executor, server, project, include_forgotten=False):
    with executor.store.connection() as db:
        rows = db.execute('SELECT * FROM backups WHERE server=? AND project=? AND status=? '
                          + ('' if include_forgotten else 'AND forgotten=0 ') + 'ORDER BY created DESC',
                          (server, project, 'succeeded')).fetchall()
    return [dict(row) for row in rows]


def count(value, high=1 << 50):
    try:
        return max(0, min(int(value), high))
    except (TypeError, ValueError):
        return 0


def record_point(db, server, project, job, origin, result, location='primary'):
    """Everything here was reported by a server, so every value is checked and coerced before storing."""
    point = result.get('recovery_point', result)
    if not isinstance(point, dict) or not re.fullmatch(r'[a-f0-9]{64}', str(point.get('snapshot', ''))):
        return
    origin = origin if origin in ('scheduled', 'manual', 'pre-deploy', 'pre-migration', 'pre-restore', 'pre-delete', 'controller') \
        else 'manual'
    try:
        seconds = max(0.0, min(float(point.get('seconds', 0)), 86400.0 * 7))
    except (TypeError, ValueError):
        seconds = 0.0
    db.execute('INSERT OR IGNORE INTO backups (id, server, project, created, status, bytes, manifest, location, origin, job, '
               'snapshot, seconds, added, files) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (secrets.token_hex(8), server, project, now(), 'succeeded', count(point.get('bytes')),
                json.dumps({'tables': count(point.get('tables'), 100000), 'rows': count(point.get('rows'))}), location, origin, job,
                point['snapshot'], seconds, count(point.get('added')), count(point.get('files'))))


# Work that must not run inside a job hook's write transaction (network calls, new jobs) ---------

PENDING = []


def later(task):
    PENDING.append(task)


def drain(executor):
    while PENDING:
        task = PENDING.pop(0)
        try:
            task(executor)
        except (ControlError, OSError, ValueError, sqlite3.Error) as error:
            print(f'backups: deferred task failed: {type(error).__name__}: {str(error)[:160]}', flush=True)


def enqueue(executor, server, project, action, args, detail, actor='system:backup'):
    return executor.store.enqueue(actor, server, project, action, args, detail)


def enqueue_in(db, server, project, action, args, detail, actor='system:backup'):
    """Queue a job inside the caller's transaction (job hooks hold a write transaction already)."""
    import executor as executor_module
    job = secrets.token_hex(16)
    try:
        db.execute('INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server, args) '
                   "VALUES (?,?,?,?,'queued',?,?,?,?,?)", (job, actor, project, action, now(), now(), detail, server, json.dumps(args)))
    except sqlite3.IntegrityError:
        return None
    executor_module.Store.record(db, {'id': job, 'actor': actor, 'server': server, 'project': project, 'action': action}, 'queued', detail)
    return job


# Job hooks --------------------------------------------------------------------------------------

def _repository(db, server, project):
    row = db.execute('SELECT * FROM backup_repositories WHERE server=? AND project=? AND status=?',
                     (server, project, 'active')).fetchone()
    return dict(row) if row else None


def build_remote(executor, db, row, args):
    """Credentials are sealed to the target server for this job only; nothing is stored there."""
    repository = _repository(db, row['server'], row['project'])
    if repository is None:
        raise ControlError('This instance has no active backup repository')
    built = {key: args[key] for key in ('kind', 'snapshot') if key in args}
    built['repository'] = agent_credentials(executor, repository, row['server'], row['id'])
    if row['action'] == 'restore-offsite':
        built['recovery_point'] = built['repository']  # A pre-restore point is always taken first.
    return built


def protect(previous):
    """Wrap a job's build step so protected changes take a recovery point first when the instance has a policy."""
    def build(executor, db, row, args):
        if previous:
            args = previous(executor, db, row, args)
        if row['action'] == 'job' and (args.get('name') not in ('export', 'import') or args.get('dry_run')):
            return args
        # Pausing a policy stops scheduled backups only; changes are still protected.
        repository = _repository(db, row['server'], row['project'])
        if repository:
            args = {**args, 'recovery_point': agent_credentials(executor, repository, row['server'], row['id'])}
        return args
    return build


def backup_finished(db, job, status, payload):
    server, project = job['server'], job['project']
    if status == 'succeeded':
        record_point(db, server, project, job['id'], payload.get('kind', 'manual'), payload)
        db.execute('UPDATE backup_policies SET last_run=?, last_success=?, failures=0, detail=? WHERE server=? AND project=?',
                   (now(), now(), payload.get('detail', ''), server, project))
        later(lambda executor: notify.clear(executor.store, f'backup-failed:{server}/{project}'))
        later(lambda executor: notify.clear(executor.store, f'overdue:{server}/{project}'))
        later(lambda executor: maintain_if_due(executor, server, project))
    else:
        detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
        # Retry within the hour rather than waiting a whole interval.
        db.execute('UPDATE backup_policies SET last_run=max(0, ? - every + 3600), failures=failures+1, detail=? '
                   'WHERE server=? AND project=?', (now(), detail, server, project))
        later(lambda executor: alert(executor, f'backup-failed:{server}/{project}', 'critical',
                                     f'Backup of {project} on {server} failed', detail))


def restored(db, job, status, payload):
    """An in-place restore leaves a production instance staged, with outbound delivery off, until it goes live again."""
    if status == 'succeeded' and isinstance(payload, dict) and payload.get('activation') == 'staged':
        db.execute("UPDATE instances SET status='staged', updated=? WHERE server=? AND project=? AND status='active'",
                   (now(), job['server'], job['project']))


def restore_test_finished(db, job, status, payload):
    server, project = job['server'], job['project']
    args = json.loads(job['args'] or '{}')
    snapshot = args.get('snapshot', '')  # What the controller asked to test, not what the server says it tested.
    detail = str(payload.get('detail') or (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0])[:300]
    checks = [{'check': str(item.get('check', ''))[:120], 'ok': item.get('ok') is True, 'detail': str(item.get('detail', ''))[:200]}
              for item in (payload.get('checks') if isinstance(payload.get('checks'), list) else [])[:20] if isinstance(item, dict)]
    passed = status == 'succeeded' and payload.get('passed') is True and bool(checks) and all(item['ok'] for item in checks)
    db.execute('INSERT INTO restore_tests VALUES (?,?,?,?,?,?,?,?,?,?,?)',
               (secrets.token_hex(8), snapshot, server, project, 'isolated', now(), 'passed' if passed else 'failed',
                float(count(payload.get('seconds'), 86400)), detail, json.dumps(checks), job['id']))
    db.execute('UPDATE backups SET verified=?, verify_status=? WHERE server=? AND project=? AND snapshot=?',
               (now(), 'passed' if passed else 'failed', server, project, snapshot))
    db.execute('UPDATE backup_policies SET last_verify=? WHERE server=? AND project=?', (now(), server, project))
    if passed:
        later(lambda executor: notify.clear(executor.store, f'restore-test:{server}/{project}'))
    else:
        later(lambda executor: alert(executor, f'restore-test:{server}/{project}', 'critical',
                                     f'Restore test of {project} on {server} failed', detail))


def observe(db, job, status, payload):
    """Recovery points taken before protected actions, and protection for newly provisioned instances."""
    if job['action'] in CONTROLLER_JOBS and status != 'succeeded':
        detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
        if job['action'] == 'controller-backup':
            ensure_policy(db, 'controller', CONTROLLER_PROJECT, DEFAULTS)
            db.execute('UPDATE backup_policies SET last_run=max(0, ? - every + 3600), failures=failures+1, detail=? '
                       'WHERE server=? AND project=?', (now(), detail, 'controller', CONTROLLER_PROJECT))
        later(lambda executor: alert(executor, f'{job["action"]}:{job["project"]}', 'critical',
                                     f'{job["action"].replace("-", " ").capitalize()} failed', detail))
        return
    if isinstance(payload, dict) and isinstance(payload.get('recovery_point'), dict):
        # Recorded whatever the action's outcome: a failed restore's safety point is what gets you back.
        point = payload['recovery_point']
        record_point(db, job['server'], job['project'], job['id'], point.get('kind', 'pre-deploy'), point)
    if job['action'] == 'provision' and status == 'succeeded':
        args = json.loads(job['args'] or '{}')
        server, project = job['server'], job['project']
        if args.get('clone'):
            return  # A development copy: the source keeps its repository, and the copy is not protected by default.
        if args.get('restore'):
            # Persisted in the same transaction, so a restart cannot lose the hand-over.
            enqueue_in(db, 'controller', f'backup:{server}:{project}', 'backup-adopt',
                       {'server': server, 'project': project, 'previous': args.get('recovered_from', '')},
                       f'Moving {project}’s backups to {server}')
            return
        profile = (args.get('instance') or {}).get('profile')
        later(lambda executor: auto_protect(executor, server, project, profile))
        # Recorded now as well, so a restart before the deferred step still leaves the CRM visibly unprotected
        # (the Backups page lists it with a Protect button) rather than silently forgotten.


def auto_protect(executor, server, project, profile):
    """Automatic policy assignment when a customer CRM is provisioned."""
    values = settings(executor)
    if not configured(executor) or (profile != 'production' and not values['demo_backups']):
        return
    if not executor.fleet.capabilities(server).get('backup'):
        alert(executor, f'unprotected:{server}/{project}', 'warning', f'{project} on {server} has no offsite backups',
              'The server’s local policy has no backup section. Add it through onboarding settings.')
        return
    with executor.store.connection(write=True) as db:
        ensure_policy(db, server, project, values)
    enqueue(executor, 'controller', f'backup:{server}:{project}', 'backup-setup', {'server': server, 'project': project},
            f'Creating the backup repository for {project}')


# Controller jobs --------------------------------------------------------------------------------

def setup_job(executor, row):
    args = json.loads(row['args'])
    repository = ensure_repository(executor, args['server'], args['project'], row['actor'])
    with executor.store.connection(write=True) as db:
        ensure_policy(db, args['server'], args['project'], settings(executor))
    return {'detail': f'Repository ready (NAS account {repository["user"]}); the first backup runs within a minute'}


def maintain_if_due(executor, server, project):
    policy = policy_row(executor, server, project)
    if policy and now() - policy['last_maintenance'] > 20 * 3600:
        enqueue(executor, 'controller', f'backup:{server}:{project}', 'backup-maintenance',
                {'server': server, 'project': project}, f'Applying retention for {project}')


def maintenance_job(executor, row):
    args = json.loads(row['args'])
    server, project = args['server'], args['project']
    repository = repository_row(executor, server, project)
    if repository is None:
        raise ControlError('No repository for this instance')
    policy = policy_row(executor, server, project) or {}
    values = settings(executor)
    _, password = passwords(executor, repository)
    url = maintenance_url(executor, repository['user'])
    listed = json.loads(restic(url, password, ['snapshots', '--json']) or b'[]')
    present = {item['id'] for item in listed}
    known = recovery_points(executor, server, project)
    known_ids = {point['snapshot'] for point in known}
    unexpected = [item['id'] for item in listed if item['id'] not in known_ids]
    missing = [point['snapshot'] for point in known if point['snapshot'] not in present]
    rules = json.loads(policy.get('retention') or '{}') or values['retention']
    _, forget = retention_plan(known, rules, values['pre_keep_days'], values['manual_keep_days'])
    targets = sorted(forget & present)
    if targets:
        restic(url, password, ['forget', *targets])
    prune_due, check_due = maintenance_due(policy)
    if prune_due:
        restic(url, password, ['prune', '--max-unused', '10%'], timeout=6 * 3600)
    if check_due:
        restic(url, password, ['check', '--read-data-subset=5%'], timeout=6 * 3600)
    with executor.store.connection(write=True) as db:
        for snapshot in targets + missing:
            db.execute('UPDATE backups SET forgotten=? WHERE server=? AND project=? AND snapshot=?', (now(), server, project, snapshot))
        db.execute('UPDATE backup_policies SET last_maintenance=? WHERE server=? AND project=?', (now(), server, project))
        if prune_due:
            db.execute('UPDATE backup_policies SET last_prune=? WHERE server=? AND project=?', (now(), server, project))
        if check_due:
            db.execute('UPDATE backup_policies SET last_check=? WHERE server=? AND project=?', (now(), server, project))
    # After recording removals, so copies of removed points leave the secondary in the same run.
    copied = replicate(executor, repository, password) if values['secondary'] else None
    if unexpected:
        alert(executor, f'unexpected:{server}/{project}', 'warning', f'{len(unexpected)} unexpected snapshot(s) in {project}’s repository',
              'Deploy did not create them, so they are never counted toward retention. Check the server for compromise.')
    if missing:
        alert(executor, f'missing:{server}/{project}', 'critical', f'{len(missing)} recovery point(s) of {project} are missing',
              'They were recorded by Deploy but are no longer in the repository. Check the NAS snapshots.')
    return {'kept': len(known) - len(targets), 'forgotten': len(targets), 'unexpected': len(unexpected), 'missing': len(missing),
            'copied': copied, 'detail': f'Kept {len(known) - len(targets)}, removed {len(targets)}, {len(unexpected)} unexpected'
                                       + (f', {copied} copied offsite' if copied is not None else '')}


def maintenance_due(policy, at=None):
    """Prune and check run weekly on their own clocks; retention runs at every maintenance."""
    at = at if at is not None else now()
    return at - int(policy.get('last_prune') or 0) >= 7 * 86400, at - int(policy.get('last_check') or 0) >= 7 * 86400


def secondary_env(executor):
    values = secret_values(executor)
    return {'AWS_ACCESS_KEY_ID': values.get('secondary_access_key', ''), 'AWS_SECRET_ACCESS_KEY': values.get('secondary_secret_key', '')}


def replicate(executor, repository, password):
    """Copy to the S3-compatible destination with credentials no customer server ever holds."""
    target = f'{settings(executor)["secondary"]}/{repository["user"]}'
    primary = {'RESTIC_FROM_REPOSITORY': maintenance_url(executor, repository['user']), 'RESTIC_FROM_PASSWORD': password}
    env = {**secondary_env(executor), **primary}
    if repository['secondary_secret']:
        secondary_password = unseal(executor, repository['secondary_secret'], 'secondary:' + repository['user'])
    else:
        secondary_password = token()
        restic(target, secondary_password, ['init', '--copy-chunker-params'], extra_env=env, timeout=300)
        with executor.store.connection(write=True) as db:
            db.execute('UPDATE backup_repositories SET secondary_secret=? WHERE user=?',
                       (seal(executor, secondary_password, 'secondary:' + repository['user']), repository['user']))
    restic(target, secondary_password, ['copy'], extra_env=env, timeout=6 * 3600)
    copies = json.loads(restic(target, secondary_password, ['snapshots', '--json'], extra_env=env) or b'[]')
    with executor.store.connection(write=True) as db:
        gone = {row[0] for row in db.execute('SELECT snapshot FROM backups WHERE forgotten>0 AND server=? AND project=?',
                                             (repository['server'], repository['project']))}
        for copy in copies:
            db.execute('UPDATE backups SET copied=? WHERE snapshot=?', (copy['id'], copy.get('original', '')))
    stale = sorted(copy['id'] for copy in copies if copy.get('original') in gone)
    if stale:
        restic(target, secondary_password, ['forget', *stale], extra_env=env)
    return len(copies) - len(stale)


def rotate(executor, repository):
    """New NAS password for a repository: every copy of the previous one stops working at once."""
    password = token()
    registrar(executor, 'ensure-user', user=repository['user'], password=password)
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE backup_repositories SET rest_secret=?, rotated=? WHERE user=?',
                   (seal(executor, password, 'rest:' + repository['user']), now(), repository['user']))


def rotate_job(executor, row):
    args = json.loads(row['args'])
    repository = repository_row(executor, args['server'], args['project'])
    rotate(executor, repository)
    return {'detail': f'NAS credentials rotated for {repository["user"]}'}


# Controller self-backup -------------------------------------------------------------------------

def controller_credentials(executor):
    values = secret_values(executor)
    if not values.get('controller_user'):
        user = 'deploy-' + secrets.token_hex(6)
        values.update(controller_user=user, controller_rest_password=token(), controller_password=token())
        registrar(executor, 'ensure-user', user=user, password=values['controller_rest_password'])
        restic(maintenance_url(executor, user, 'state'), values['controller_password'], ['init'], timeout=300)
        save_secret_values(executor, values)
    repository = with_credentials(settings(executor)['servers_url'], values['controller_user'], values['controller_rest_password'],
                                  f'{values["controller_user"]}/state')
    return values, repository


def controller_backup_job(executor, row):
    values, repository = controller_credentials(executor)
    state = executor.backup_state_dir
    stage = state / 'self-backup' / 'vlyntro-controller'
    shutil.rmtree(stage.parent, ignore_errors=True)
    stage.mkdir(parents=True, mode=0o700)
    started = time.monotonic()
    try:
        with sqlite3.connect(executor.store.path) as source, sqlite3.connect(stage / 'control.db') as target:
            source.backup(target)  # Online, consistent copy while the controller keeps running.
        for name in ('controller-identity.json', 'crm-webhook-secret'):
            if (state / name).exists():
                shutil.copy2(state / name, stage / name)
        raw = restic(repository, values['controller_password'], ['backup', str(stage), '--host', CONTROLLER_PROJECT,
                                                                  '--tag', 'kind:controller', '--quiet', '--json'])
    finally:
        shutil.rmtree(stage.parent, ignore_errors=True)
    result = json.loads(raw.decode().strip().splitlines()[-1])
    point = {'snapshot': result['snapshot_id'], 'bytes': result.get('total_bytes_processed', 0),
             'added': result.get('data_added_packed', 0), 'files': result.get('total_files_processed', 0),
             'seconds': round(time.monotonic() - started, 1)}
    controller_retention(executor, values)
    with executor.store.connection(write=True) as db:
        record_point(db, 'controller', CONTROLLER_PROJECT, row['id'], 'controller', point)
        ensure_policy(db, 'controller', CONTROLLER_PROJECT, settings(executor), every=settings(executor)['controller_every'])
        db.execute('UPDATE backup_policies SET last_run=?, last_success=?, failures=0 WHERE server=? AND project=?',
                   (now(), now(), 'controller', CONTROLLER_PROJECT))
    return {**point, 'detail': f'Controller state backed up ({point["snapshot"][:8]})'}


def controller_retention(executor, values):
    """The controller's own repository follows the same explicit-ID retention as customer repositories."""
    known = recovery_points(executor, 'controller', CONTROLLER_PROJECT)
    _, forget = retention_plan(known, {'last': 7, 'daily': 14, 'weekly': 8, 'monthly': 12})
    if not forget:
        return
    url = maintenance_url(executor, values['controller_user'], 'state')
    present = {item['id'] for item in json.loads(restic(url, values['controller_password'], ['snapshots', '--json']) or b'[]')}
    targets = sorted(forget & present)
    if targets:
        restic(url, values['controller_password'], ['forget', *targets])
    with executor.store.connection(write=True) as db:
        for snapshot in forget:
            db.execute('UPDATE backups SET forgotten=? WHERE server=? AND project=? AND snapshot=?',
                       (now(), 'controller', CONTROLLER_PROJECT, snapshot))


def restore_controller(repository, password, target, snapshot='latest', force=False):
    """Disaster recovery without a running controller: restore state files into an empty directory."""
    target = Path(target)
    if (target / 'control.db').exists() and not force:
        raise ControlError(f'{target} already holds a controller database; pass --force to replace it')
    with tempfile.TemporaryDirectory() as scratch:
        restic(repository, password, ['restore', snapshot, '--target', scratch], timeout=3600)
        found = next(Path(scratch).rglob('control.db'), None)
        if found is None:
            raise ControlError('The recovery point holds no controller database')
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        for item in found.parent.iterdir():
            shutil.copy2(item, target / item.name)
    import schema
    with sqlite3.connect(target / 'control.db') as db:
        verified, broken = schema.verify_chain(db)
    identity = json.loads((target / 'controller-identity.json').read_text()) if (target / 'controller-identity.json').exists() else None
    return {'entries': verified, 'broken': broken, 'identity': bool(identity)}


# Recovery onto a newly provisioned server ---------------------------------------------------------

def fenced(db, server, project):
    row = db.execute('SELECT target FROM fences WHERE server=? AND project=?', (server, project)).fetchone()
    return row[0] if row else None


def fence(db, executor, actor, server, project, target):
    """Cut a server off from a project before its backup credentials are rotated for a recovery elsewhere.

    In one transaction: the repository stops being issued to anyone (status 'recovering'), nothing more is dispatched
    to the old server for this project, and commands it has not collected yet are withdrawn. Rotation only happens
    after this commits, so the old server can never be handed the new password.
    """
    db.execute('INSERT OR IGNORE INTO fences (server, project, target, reason, actor, created) VALUES (?,?,?,?,?,?)',
               (server, project, target, 'recovered onto ' + target, actor, now()))
    db.execute("UPDATE backup_repositories SET status='recovering' WHERE server=? AND project=?", (server, project))
    withdrawn = [row['job'] for row in db.execute(
        "SELECT job FROM commands WHERE server=? AND project=? AND status='pending'", (server, project))]
    db.execute("UPDATE commands SET status='cancelled', finished=? WHERE server=? AND project=? AND status='pending'",
               (now(), server, project))
    for job in withdrawn:
        db.execute("UPDATE jobs SET status='failed', updated=?, detail=? WHERE id=? AND status IN ('dispatched','queued')",
                   (now(), f'Withdrawn: {project} is being recovered onto {target}', job))
    lifecycle.audit(executor, db, actor, server, project, 'recovery', 'fenced',
                    f'Nothing more is sent to {server} for {project}; {len(withdrawn)} undelivered command(s) withdrawn')


def guard_dispatch(original):
    """Refuse to build any command for a fenced server and project, whatever the action."""
    def command_args(executor, db, row, archive):
        target = fenced(db, row['server'], row['project'])
        if target:
            raise ControlError(f'{row["project"]} on {row["server"]} was fenced when it was recovered onto {target}; '
                               'nothing is sent to that server for it')
        return original(db, row, archive)
    return command_args


def recover(executor, actor, request):
    """Rebuild a production instance on another onboarded server from its latest (or a chosen) recovery point."""
    instance = lifecycle.instance_row(executor, lifecycle.text(request, 'instance', 16))
    target = lifecycle.text(request, 'target', 63)
    phrase = f'RECOVER {instance["project"]}@{target}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to recover')
    repository = repository_row(executor, instance['server'], instance['project'])
    if repository is None:
        raise ControlError('This instance has no backups to recover from')
    if target == instance['server']:
        raise ControlError('Choose a different server; to roll back in place, use Restore')
    capabilities = executor.fleet.capabilities(target)
    if not capabilities.get('packages') or not capabilities.get('backup'):
        raise ControlError('The target server must be onboarded with packaged instances and backups enabled')
    points = recovery_points(executor, instance['server'], instance['project'])
    verified = next((p['snapshot'] for p in points if p.get('verify_status') == 'passed'), None)
    snapshot = lifecycle.text(request, 'snapshot', 64) or verified or (points[0]['snapshot'] if points else '')
    if snapshot not in {p['snapshot'] for p in points}:
        raise ControlError('Choose a recovery point Deploy recorded; it never restores an unrecorded snapshot')
    with executor.store.connection(write=True) as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (target, instance['project'])).fetchone():
            raise ControlError(f'{target} already has {instance["project"]}; a recovery may already be running')
        started = fenced(db, instance['server'], instance['project'])
        if started and started != target:
            raise ControlError(f'A recovery of {instance["project"]} onto {started} was started; resume it onto {started}')
        # Fence first and commit: from here on nothing for this project is built or sent to the old server, so
        # it can never receive the password the next step creates. An interrupted recovery resumes from here.
        fence(db, executor, actor, instance['server'], instance['project'], target)
    # Then cut the old server's NAS access: its current password stops working, whatever it does next.
    rotate(executor, repository)
    repository = repository_row(executor, instance['server'], instance['project'])
    manifest = lifecycle.template(executor, instance['template'], instance['version'])
    spec = package.check_instance(manifest, {'profile': 'production', 'project': instance['project'], 'activation': 'staged',
                                             'branding': instance['spec'].get('branding', {}),
                                             'modules': instance['spec'].get('modules', []), 'hostnames': instance['hostnames']})
    job = secrets.token_hex(16)
    new_id = secrets.token_hex(8)
    with executor.store.connection(write=True) as db:
        db.execute("INSERT INTO instances VALUES (?,?,?,?,'production',?,?,'provisioning',?,?,0,?,?,?,'')",
                   (new_id, instance['customer'], target, instance['project'], manifest['name'], manifest['version'],
                    json.dumps(instance['hostnames']), json.dumps({**instance['spec'], 'recovered_from': instance['id']}),
                    now(), now(), job))
        lifecycle.audit(executor, db, actor, target, instance['project'], 'recovery', 'started',
                        f'From {instance["server"]}, recovery point {snapshot[:8]}')
    sealed = agent_credentials(executor, repository, target, job)
    queued = executor.store.enqueue(actor, target, instance['project'], 'provision',
                                    {'manifest': manifest, 'instance': spec, 'gate': False, 'sample_data': False,
                                     'restore': sealed, 'restore_snapshot': snapshot, 'recovered_from': instance['server']},
                                    f'Recovering {instance["project"]} from its offsite backup', job)
    if queued is None:
        raise ControlError('Another job is active on the target for this project')
    return {'instance': new_id, 'job': job}


def adopt_job(executor, row):
    """After a recovery: the repository, policy and history follow the instance to its new server."""
    args = json.loads(row['args'])
    server, project, previous = args['server'], args['project'], args['previous']
    with executor.store.connection(write=True) as db:
        for table in ('backup_repositories', 'backup_policies', 'backups', 'restore_tests'):
            db.execute(f'UPDATE {table} SET server=? WHERE server=? AND project=?', (server, previous, project))
        db.execute("UPDATE backup_repositories SET status='active' WHERE server=? AND project=? AND status='recovering'",
                   (server, project))
        db.execute("UPDATE instances SET status='replaced', updated=? WHERE server=? AND project=? AND status IN ('active','staged','suspended')",
                   (now(), previous, project))
        lifecycle.audit(executor, db, row['actor'], server, project, 'recovery', 'completed', f'Backups moved from {previous}')
    return {'detail': f'Backups, policy and recovery points moved from {previous} to {server}'}


# A restore test that cannot be queued is only reported once it is this much later than due: the scheduler's own
# queued test, or a deploy that briefly holds the project's slot, would otherwise raise a false warning every cycle.
RESTORE_TEST_GRACE = 6 * 3600


def alert_quietly(executor, *args):
    """A failure to send one alert (for example unreadable notification settings) must not stop the rest of the tick."""
    try:
        alert(executor, *args)
    except (vault.VaultError, ValueError, sqlite3.Error, ControlError, OSError) as error:
        # ValueError covers binascii.Error and JSONDecodeError from a damaged sealed secret or settings row.
        print(f'backups: alert {args[0]} ({args[1]}) not sent: {type(error).__name__}: {str(error)[:160]}', flush=True)


def restore_test_holds_slot(executor, server, project):
    with executor.store.connection() as db:
        return db.execute(f"SELECT 1 FROM jobs WHERE server=? AND project=? AND action='restore-test' AND status IN {schema.ACTIVE}",
                          (server, project)).fetchone() is not None


# Scheduler --------------------------------------------------------------------------------------

def tick(executor):
    if not configured(executor):
        return
    values, at = settings(executor), now()
    with executor.store.connection() as db:
        policies = [dict(row) for row in db.execute(
            "SELECT p.*, r.created AS since FROM backup_policies p JOIN backup_repositories r ON r.server=p.server AND r.project=p.project "
            "WHERE p.enabled=1 AND r.status='active'")]
    for policy in policies:
        server, project = policy['server'], policy['project']
        if at - policy['last_run'] >= policy['every']:
            # Whether or not it could be queued (another job may hold the project's slot), the overdue check below still runs.
            enqueue(executor, server, project, 'backup-offsite', {'kind': 'scheduled'}, 'Scheduled backup')
        else:
            points = recovery_points(executor, server, project)
            if points and at - policy['last_verify'] >= policy['verify_every']:
                key = f'restore-test-blocked:{server}/{project}'
                if enqueue(executor, server, project, 'restore-test', {'snapshot': points[0]['snapshot']}, 'Scheduled restore test'):
                    notify.clear(executor.store, key)
                # Warn only when something other than a restore test holds the slot, and has for long enough. A
                # policy never verified has last_verify 0, so the wait is measured from its oldest recovery point,
                # the earliest moment a test could have been due.
                elif (not restore_test_holds_slot(executor, server, project)
                      and at - (policy['last_verify'] or points[-1]['created']) >= policy['verify_every'] + RESTORE_TEST_GRACE):
                    alert_quietly(executor, key, 'warning', f'Restore test of {project} could not be queued',
                          'Another job is active or awaiting review for this project. Finish or cancel it so scheduled tests can run.')
        # A policy that never succeeded is measured from when its repository was created.
        since = policy['last_success'] or policy['since']
        if at - since > 2 * policy['every'] + 3600:
            alert_quietly(executor, f'overdue:{server}/{project}', 'critical', f'No successful backup of {project} for '
                  f'{(at - since) // 3600} hours', 'Check the server, the agent and the backup server, and any job awaiting review.')
    control = policy_row(executor, 'controller', CONTROLLER_PROJECT)
    if control is None or at - control['last_run'] >= values['controller_every']:
        enqueue(executor, 'controller', CONTROLLER_PROJECT, 'controller-backup', {}, 'Controller self-backup')
    refresh_usage(executor)


def refresh_usage(executor, force=False):
    with executor.store.connection() as db:
        row = db.execute("SELECT value FROM settings WHERE key='backups.usage'").fetchone()
    cached = json.loads(row[0]) if row else {}
    if cached and not force and now() - cached.get('measured', 0) < 3600:
        return cached
    try:
        usage = registrar(executor, 'usage', fresh=True)
    except ControlError as error:
        alert(executor, 'backup-server-unreachable', 'critical', 'The backup server is unreachable', str(error))
        return cached
    notify.clear(executor.store, 'backup-server-unreachable')
    with executor.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('backups.usage', ?)", (json.dumps(usage),))
    sizes = usage.get('repositories') or {}
    for user, size in sizes.items():
        if usage.get('total') and size > 0.25 * usage['total']:
            alert(executor, f'repository-size:{user}', 'warning', f'Repository {user} uses {round(100 * size / usage["total"])}% '
                  'of the backup volume', 'A single server is filling the shared volume. Check it for runaway data or abuse.')
    used = 1 - usage['free'] / usage['total'] if usage.get('total') else 0
    if used >= settings(executor)['storage_warn']:
        alert(executor, 'backup-storage', 'warning', f'Backup storage is {round(used * 100)}% full',
              'Add capacity or shorten retention before backups start failing.')
    return usage


# Views and operator routes ----------------------------------------------------------------------

def overview_view(executor, actor, operator, request):
    values = settings(executor)
    with executor.store.connection() as db:
        repositories = [dict(row) for row in db.execute('SELECT server, project, user, status, created, rotated, '
                                                         "secondary_secret != '' AS secondary FROM backup_repositories")]
        policies = {(row['server'], row['project']): dict(row) for row in db.execute('SELECT * FROM backup_policies')}
        points = [dict(row) for row in db.execute('SELECT * FROM backups WHERE status=? AND forgotten=0 ORDER BY created DESC',
                                                  ('succeeded',))]
        tests = [dict(row) for row in db.execute('SELECT * FROM restore_tests ORDER BY at DESC LIMIT 200')]
        usage = db.execute("SELECT value FROM settings WHERE key='backups.usage'").fetchone()
        instances = [dict(row) for row in db.execute("SELECT i.id, i.server, i.project, i.kind, i.status, c.company FROM instances i "
                                                       "LEFT JOIN customers c ON c.id=i.customer WHERE i.status IN ('active','staged','suspended')")]
        jobs = [dict(row) for row in db.execute("SELECT id, server, project, action, status, updated, detail FROM jobs WHERE action IN "
                                                  "('backup-offsite','restore-test','restore-offsite','backup-setup','backup-maintenance',"
                                                  "'controller-backup') ORDER BY updated DESC LIMIT 40")]
    rows = []
    for repository in repositories:
        key = (repository['server'], repository['project'])
        policy = policies.get(key, {})
        own = [p for p in points if (p['server'], p['project']) == key]
        own_tests = [t for t in tests if (t['server'], t['project']) == key]
        rows.append({**repository, 'policy': policy, 'latest': own[0] if own else None, 'points': len(own),
                     'bytes': sum(p['added'] for p in own), 'test': own_tests[0] if own_tests else None,
                     'next_run': (policy.get('last_run', 0) + policy.get('every', 0)) if policy.get('enabled') else 0,
                     'company': next((i['company'] for i in instances if (i['server'], i['project']) == key), '')})
    controller = [p for p in points if p['project'] == CONTROLLER_PROJECT]
    protected = {(r['server'], r['project']) for r in repositories}
    unprotected = [i for i in instances if i['kind'] == 'production' and (i['server'], i['project']) not in protected]
    secrets_present = secret_values(executor) if operator else {}
    return {'settings': {key: values[key] for key in DEFAULTS}, 'configured': configured(executor),
            'notifications': bool(values['webhook_url']), 'secondary': bool(values['secondary']),
            'maintenance_set': bool(secrets_present.get('maintenance_password')) if operator else None,
            'usage': json.loads(usage[0]) if usage else None, 'repositories': rows, 'unprotected': unprotected,
            'controller': {'latest': controller[0] if controller else None, 'points': len(controller),
                           'policy': policies.get(('controller', CONTROLLER_PROJECT), {})},
            'jobs': jobs, 'controller_fingerprint': executor.fleet.fingerprint,
            'controller_key': executor.fleet.identity.sign_public}


def detail_view(executor, actor, operator, request):
    server, project = lifecycle.text(request, 'server', 63), lifecycle.text(request, 'project', 64)
    repository = repository_row(executor, server, project)
    if repository is None:
        raise ControlError('Backup repository not found')
    with executor.store.connection() as db:
        tests = [dict(row) for row in db.execute('SELECT * FROM restore_tests WHERE server=? AND project=? ORDER BY at DESC LIMIT 20',
                                                 (server, project))]
        instance = db.execute("SELECT i.*, c.company FROM instances i LEFT JOIN customers c ON c.id=i.customer WHERE i.server=? "
                              "AND i.project=? ORDER BY i.created DESC LIMIT 1", (server, project)).fetchone()
        jobs = [dict(row) for row in db.execute('SELECT id, action, status, updated, detail FROM jobs WHERE (server=? AND project=?) '
                                                 'OR project=? ORDER BY updated DESC LIMIT 20', (server, project, f'backup:{server}:{project}'))]
    servers = [row for row in executor.fleet.servers() if row['host'] != server
               and executor.fleet.capabilities(row['host']).get('backup')]
    for test in tests:
        test['checks'] = json.loads(test['checks'])
    return {'repository': {key: repository[key] for key in ('server', 'project', 'user', 'status', 'created', 'rotated')},
            'policy': policy_row(executor, server, project), 'points': recovery_points(executor, server, project),
            'tests': tests, 'jobs': jobs, 'instance': dict(instance) if instance else None,
            'targets': [{'host': row['host'], 'label': row['label']} for row in servers]}


def number(request, key, low, high, default):
    raw = request.get(key, '')
    if raw in ('', None):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as error:
        raise ControlError(f'{key.replace("_", " ").capitalize()} must be a number') from error
    if not low <= value <= high:
        raise ControlError(f'{key.replace("_", " ").capitalize()} must be between {low} and {high}')
    return value


def save_settings(executor, actor, request):
    values = settings(executor)
    text = lambda key, limit=300: lifecycle.text(request, key, limit)
    for key in ('servers_url', 'maintenance_url', 'registrar_url', 'webhook_url'):
        if key in request:
            value = text(key).rstrip('/')
            local = re.fullmatch(r'http://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/\S*)?', value)
            if value and not (URL.fullmatch(value) if key != 'webhook_url' else value.startswith('https://') or local):
                raise ControlError(f'{key.replace("_", " ").capitalize()} must be an http(s) origin such as https://nas.example.ts.net:8000')
            values[key] = value
    if 'restic_image' in request and text('restic_image'):
        if not re.fullmatch(r'[a-z0-9./:_-]+@sha256:[a-f0-9]{64}', text('restic_image')):
            raise ControlError('The restic image must be pinned by digest')
        values['restic_image'] = text('restic_image')
    if 'secondary' in request:
        if text('secondary') and not SECONDARY.fullmatch(text('secondary')):
            raise ControlError('The secondary destination must look like s3:https://host/bucket')
        values['secondary'] = text('secondary')
    if 'network' in request and text('network'):
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}', text('network')):
            raise ControlError('The network must be a Docker network name')
        values['network'] = text('network')
    values['every'] = int(number(request, 'every_hours', 1, 168, values['every'] / 3600) * 3600)
    values['verify_every'] = int(number(request, 'verify_days', 1, 90, values['verify_every'] / 86400) * 86400)
    retention = dict(values['retention'])
    for key in ('last', 'daily', 'weekly', 'monthly'):
        retention[key] = int(number(request, f'keep_{key}', 0 if key != 'last' else 1, 400, retention[key]))
    values['retention'] = retention
    stored = secret_values(executor)
    for key in ('secondary_access_key', 'secondary_secret_key'):
        if text(key):
            stored[key] = text(key)
    stored.setdefault('webhook_secret', token())
    with executor.store.connection(write=True) as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (SETTINGS, json.dumps(values)))
        lifecycle.audit(executor, db, actor, 'controller', 'backups', 'setting', 'updated', 'Backup settings saved')
    if values['registrar_url'] and not stored.get('maintenance_password'):
        stored['maintenance_password'] = token()
        registrar(executor, 'ensure-maintenance', password=stored['maintenance_password'])
    save_secret_values(executor, stored)
    return {'configured': configured(executor)}


def instance_target(executor, request):
    server, project = lifecycle.text(request, 'server', 63), lifecycle.text(request, 'project', 64)
    if repository_row(executor, server, project) is None:
        raise ControlError('This instance is not protected yet')
    return server, project


def queue(executor, actor, server, project, action, args, detail):
    if project not in executor.fleet.policy(server):
        raise ControlError(f'{server} has not reported {project} yet; try again in a minute')
    if action not in executor.remote_actions(server, project):
        raise ControlError('The server’s local policy does not allow this backup action')
    job = executor.store.enqueue(actor, server, project, action, args, detail)
    if job is None:
        raise ControlError('Another job is running for this instance; try again when it finishes')
    return job


def backup_now(executor, actor, request):
    server, project = instance_target(executor, request)
    return queue(executor, actor, server, project, 'backup-offsite', {'kind': 'manual'}, 'Manual backup')


def test_now(executor, actor, request):
    server, project = instance_target(executor, request)
    points = recovery_points(executor, server, project)
    if not points:
        raise ControlError('There is no recovery point to test yet')
    snapshot = lifecycle.text(request, 'snapshot', 64) or points[0]['snapshot']
    return queue(executor, actor, server, project, 'restore-test', {'snapshot': snapshot}, 'Restore test')


def restore_now(executor, actor, request):
    server, project = instance_target(executor, request)
    snapshot = lifecycle.text(request, 'snapshot', 64)
    if snapshot not in {p['snapshot'] for p in recovery_points(executor, server, project)}:
        raise ControlError('Choose a recovery point to restore')
    phrase = f'RESTORE {project}@{server}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to restore')
    return queue(executor, actor, server, project, 'restore-offsite', {'snapshot': snapshot},
                 f'Restore from recovery point {snapshot[:8]}')


def protect_now(executor, actor, request):
    server, project = lifecycle.text(request, 'server', 63), lifecycle.text(request, 'project', 64)
    if not configured(executor):
        raise ControlError('Configure the backup server in Settings first')
    if not executor.fleet.capabilities(server).get('backup'):
        raise ControlError('This server’s local policy does not enable backups yet')
    with executor.store.connection(write=True) as db:
        ensure_policy(db, server, project, settings(executor))
    job = enqueue(executor, 'controller', f'backup:{server}:{project}', 'backup-setup', {'server': server, 'project': project},
                  f'Creating the backup repository for {project}', actor)
    if job is None:
        raise ControlError('Setup is already running')
    return job


def save_policy(executor, actor, request):
    server, project = instance_target(executor, request)
    policy = policy_row(executor, server, project)
    retention = json.loads(policy['retention'] or '{}')
    for key in ('last', 'daily', 'weekly', 'monthly'):
        retention[key] = int(number(request, f'keep_{key}', 0 if key != 'last' else 1, 400, retention.get(key, 0)))
    every = int(number(request, 'every_hours', 1, 168, policy['every'] / 3600) * 3600)
    verify = int(number(request, 'verify_days', 1, 90, policy['verify_every'] / 86400) * 86400)
    enabled = 0 if request.get('paused') in ('on', 'true', True) else 1
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE backup_policies SET every=?, verify_every=?, retention=?, enabled=?, updated=? WHERE server=? AND project=?',
                   (every, verify, json.dumps(retention), enabled, now(), server, project))
        lifecycle.audit(executor, db, actor, server, project, 'backup', 'policy updated',
                        f'every {every // 3600} h, tests every {verify // 86400} d' + ('' if enabled else ', paused'))
    return {'server': server, 'project': project}


def controller_backup_now(executor, actor, request):
    if not configured(executor):
        raise ControlError('Configure the backup server in Settings first')
    job = enqueue(executor, 'controller', CONTROLLER_PROJECT, 'controller-backup', {}, 'Controller self-backup', actor)
    if job is None:
        raise ControlError('A controller backup is already running')
    return job


def reveal_controller(executor, actor, request):
    """For the password manager: what disaster recovery needs if this controller is lost. Audited."""
    values, repository = controller_credentials(executor)
    with executor.store.connection(write=True) as db:
        lifecycle.audit(executor, db, actor, 'controller', CONTROLLER_PROJECT, 'backup', 'credentials viewed',
                        'Controller backup credentials shown for the password manager')
    return {'purpose': 'controller backup credentials', 'repository': repository, 'password': values['controller_password'],
            'expires': now() + 600}


def install(executor, state_dir):
    executor.backup_state_dir = Path(state_dir)
    for action, timeout in REMOTE.items():
        executor.job_actions[action] = {'build': build_remote, 'timeout': timeout}
    for action in PROTECTED:
        spec = executor.job_actions.setdefault(action, {})
        spec['build'] = protect(spec.get('build'))
    controller = {'backup-setup': setup_job, 'backup-maintenance': maintenance_job, 'controller-backup': controller_backup_job,
                  'backup-replicate': lambda executor, row: {'detail': 'Copied during maintenance'}, 'backup-rotate': rotate_job,
                  'backup-adopt': adopt_job}
    for action, function in controller.items():
        executor.job_actions[action] = {'controller': function}
    original = executor.remote_actions

    def remote_actions(server, project):
        actions = original(server, project)
        return actions + list(CONTROLLER_JOBS) if server == 'controller' else actions
    executor.remote_actions = remote_actions
    executor.command_args = guard_dispatch(executor.command_args).__get__(executor)
    executor.fleet.completions['restore-offsite'] = restored
    # A restored production instance comes back staged; the generic go-live is what makes it active again.
    executor.fleet.completions.setdefault('go-live', lifecycle.instance_finished('active'))
    executor.fleet.completions['backup-offsite'] = backup_finished
    executor.fleet.completions['restore-test'] = restore_test_finished
    executor.fleet.observers.append(observe)
    executor.ticks.append(tick)
    executor.pumps.append(drain)
    executor.views.update({'backups': overview_view, 'backup': detail_view})
    executor.operator_routes.update({'backup-settings': save_settings, 'backup-now': backup_now, 'backup-test': test_now,
                                     'backup-restore': restore_now, 'backup-protect': protect_now, 'backup-policy': save_policy,
                                     'backup-recover': recover, 'controller-backup-now': controller_backup_now,
                                     'controller-backup-reveal': reveal_controller})


def main(argv=None):
    """Disaster recovery: restore controller state from the NAS without a running controller."""
    parser = argparse.ArgumentParser(description='Restore Vlyntro Deploy controller state from its offsite backup')
    parser.add_argument('mode', choices=('restore-controller',))
    parser.add_argument('--repository-file', required=True, help='File holding the repository URL from the password manager')
    parser.add_argument('--password-file', required=True, help='File holding the repository password')
    parser.add_argument('--target', required=True, help='Empty controller state directory')
    parser.add_argument('--snapshot', default='latest')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args(argv)
    repository = Path(args.repository_file).read_text().strip()
    password = Path(args.password_file).read_text().strip()
    try:
        result = restore_controller(repository, password, args.target, args.snapshot, args.force)
    except ControlError as error:
        sys.exit(f'restore failed: {error}')
    print(f'Restored controller state into {args.target}: journal chain '
          + ('verified' if result['broken'] is None else f'broken at {result["broken"]}') + f' ({result["entries"]} entries); '
          + ('controller identity restored, agents reconnect unchanged.' if result['identity'] else 'no controller identity found.'))


if __name__ == '__main__':
    main()
