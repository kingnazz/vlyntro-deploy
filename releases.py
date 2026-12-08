"""Phase 7: production releases of reviewed repository applications.

A commit becomes a production release only through an explicit operator promotion of a release that already ran
healthy on staging. A GitHub build alone never deploys anything to production.

Each promotion is a persisted plan (``production_releases``) advanced by the controller's pump, one observed step at
a time. The plan holds the only lock for its production project, so two promotions, a promotion and a rollback, or a
retry after a controller restart can never run side by side. Every state change is a compare-and-set on the plan's
``generation``, so a stale writer (an earlier pump, a restarted controller) cannot move a plan it no longer owns.

What the plan relies on and does not change:
- the signed job path and the agent's fail-closed ``upgrade`` (stop-first, previous version restored byte for byte,
  or the project blocked when that cannot be proven);
- immutable releases: the registered manifest digest, the image digest and the repository approval's policy digest;
- the owned-DNS ledger (``application_dns``) for automatic production names.

A failed health check after an update of a release without a database rolls back to the release that ran before.

Phase 8 adds releases with data (``appspec``): a Deploy-pinned PostgreSQL database with an explicit migration, data
volumes and a background worker. For those an update first takes a recovery point and proves it restores in an
isolated container (``protect``), then the agent's upgrade takes its own pre-update point, stops the old release, runs
the migration and starts the new one. A new release that is unhealthy after its migration is never rolled back
automatically: an older image does not undo a migration. The operator chooses to fix forward, to roll back the image
keeping the data, or to roll back and restore the pre-update recovery point (``rollback`` with ``mode=restore``), with
the data loss that implies spelled out in the typed confirmation.
"""
import hashlib
import json
import os
import secrets
import sqlite3
import time

import applications
import appspec
import backups
import lifecycle
import package
import repositories
from control import ControlError

TERMINAL = ('active', 'rolled back', 'failed', 'needs review', 'cancelled')
HEALTH_ATTEMPTS = 10
HEALTH_SPACING = 30
STALL = 3 * 3600  # A plan whose job has not finished after this is reported, never retried blindly.
HEADROOM = 0.10
KINDS = {'first': ('preflight', 'deploy', 'activate'),
         'update': ('preflight', 'upgrade', 'verify'),
         'update-data': ('preflight', 'protect', 'upgrade', 'verify'),
         'rollback': ('preflight', 'upgrade', 'verify'),
         'rollback-restore': ('preflight', 'upgrade', 'restore', 'activate', 'verify')}
LABELS = {'preflight': 'Preflight checks', 'deploy': 'Create, route and verify the production instance',
          'activate': 'Activate (background jobs, email and webhooks on)', 'upgrade': 'Replace the running release',
          'verify': 'Verify HTTPS and health from the server', 'revert': 'Return to the previous release',
          'protect': 'Back up, and prove the backup restores, before the migration',
          'restore': 'Restore the pre-update recovery point'}
RESTORE_FRESH = 8 * 86400


def now():
    return int(time.time())


def text(request, key, limit=200, required=False):
    return lifecycle.text(request, key, limit, required)


def namespace():
    """The administrator's automatic production domain (fleet.env), for example apps.northwind.example. Optional."""
    value = (os.environ.get('VLYNTRO_PRODUCTION_NAMESPACE') or '').strip().lower()
    return value if package.HOSTNAME.fullmatch(value) else ''


def staging_namespace():
    return os.environ.get('VLYNTRO_APPLICATION_NAMESPACE') or 'apps.vlyntro.com'


# Plans ------------------------------------------------------------------------------------------------------------

def load(db, release_id):
    row = db.execute('SELECT * FROM production_releases WHERE id=?', (release_id,)).fetchone()
    if row is None:
        raise ControlError('Release not found')
    plan = dict(row)
    plan['steps'], plan['hostnames'] = json.loads(plan['steps']), json.loads(plan['hostnames'])
    return plan


def save(db, plan, **changes):
    """Compare-and-set on the generation: a writer holding an older copy changes nothing and learns so."""
    plan.update(changes)
    if plan['state'] in TERMINAL and plan['state'] != 'needs review':
        plan['lock'] = None  # 'needs review' keeps the lock: nothing may act on an unknown outcome until resolved.
    updated = db.execute(
        'UPDATE production_releases SET state=?, steps=?, job=?, detail=?, application=?, previous=?, recovery_point=?, '
        'lock=?, generation=generation+1, updated=? WHERE id=? AND generation=?',
        (plan['state'], json.dumps(plan['steps']), plan['job'], plan['detail'][:600], plan['application'], plan['previous'],
         plan['recovery_point'], plan['lock'], now(), plan['id'], plan['generation'])).rowcount
    if not updated:
        raise Stale(plan['id'])
    plan['generation'] += 1
    return plan


class Stale(ControlError):
    def __init__(self, release_id):
        super().__init__(f'Release {release_id} changed while it was being advanced')


def step(plan, key, status, detail='', **extra):
    for item in plan['steps']:
        if item['key'] == key:
            item.update(status=status, detail=detail[:400], at=now(), **extra)
    return plan


def current_step(plan):
    return next((item for item in plan['steps'] if item['status'] in ('pending', 'running')), None)


def audit(executor, db, actor, plan, event, detail=''):
    applications.audit(executor, db, actor, plan['server'], plan['project'], 'release', event,
                       f'{plan["repository"]} {plan["revision"][:12]} {detail}'.strip())


# Preflight --------------------------------------------------------------------------------------------------------

def verified_on_staging(db, source):
    """The revision the staging app runs now, and only if its latest deploy, update or rollback succeeded there."""
    last = db.execute("SELECT kind, status FROM deployments WHERE instance=? AND kind IN ('deploy','update','rollback') "
                      'ORDER BY created DESC, rowid DESC LIMIT 1', (source['id'],)).fetchone()
    return last is not None and last['status'] == 'succeeded' and source['status'] == 'active'


def memory_of(manifest, size):
    """Memory the release reserves at a size: every long-running service, and its database."""
    total = 0
    for service in manifest['services'].values():
        limits = service.get('resources', {})
        total += (limits.get('production') or limits.get('demo') or {}).get('mem_limit') or 0
    if manifest.get('database'):
        total += package.DATABASE_LIMITS['mem_limit']
    return int(total * package.SIZES.get(size, 1.0))


def capacity(executor, host):
    """Measured memory and what Deploy-managed applications already reserve there. Nothing here moves workloads."""
    snapshot, _, at = executor.fleet.snapshot(host)
    resources = (snapshot or {}).get('resources', {})
    total, used = int(resources.get('memory_total') or 0), int(resources.get('memory_used') or 0)
    reserved = 0
    with executor.store.connection() as db:
        for row in db.execute("SELECT template, version, spec FROM instances WHERE server=? AND status IN "
                              "('provisioning','active','staged','suspended')", (host,)):
            try:
                manifest = lifecycle.template(executor, row['template'], row['version'])
            except ControlError:
                continue
            reserved += memory_of(manifest, json.loads(row['spec']).get('deploy', {}).get('size', 'standard'))
    return {'total': total, 'used': used, 'free': max(total - used, 0), 'reserved': reserved, 'at': at}


def backups_ready(executor):
    return backups.configured(executor)


def production_servers(executor):
    out = []
    for row in executor.fleet.servers():
        capabilities = executor.fleet.capabilities(row['host'])
        if row['environment'] != 'production' or not capabilities.get('repository_release'):
            continue
        out.append({'host': row['host'], 'label': row['label'], 'presence': row['presence'],
                    'capacity': capacity(executor, row['host'])})
    return out


def recommend(servers, needed):
    """Placement advice from measured capacity and reservations: the online server left with the most memory."""
    fits = [item for item in servers if item['presence'] == 'online' and fits_on(item['capacity'], needed)[0]]
    fits.sort(key=lambda item: item['capacity']['total'] - item['capacity']['reserved'] - needed, reverse=True)
    return fits[0]['host'] if fits else ''


def fits_on(measured, needed):
    if not measured['total']:
        return False, 'The server has not reported its memory yet'
    if measured['free'] < needed * (1 + HEADROOM):
        return False, f'Needs {needed >> 20} MiB free with 10% headroom; {measured["free"] >> 20} MiB is free'
    if measured['reserved'] + needed > measured['total'] * (1 - HEADROOM):
        return False, (f'Reservations would reach {(measured["reserved"] + needed) >> 20} MiB of '
                       f'{measured["total"] >> 20} MiB; keep 10% for the system')
    return True, f'{needed >> 20} MiB fits: {measured["free"] >> 20} MiB free, {measured["reserved"] >> 20} MiB reserved'


def preflight(executor, source, manifest, server, project, hostnames, size, existing=None):
    """Every check, passed or not, so the operator sees the whole picture. Raises nothing; the caller decides."""
    checks = []

    def check(key, ok, detail):
        checks.append({'key': key, 'ok': bool(ok), 'detail': detail})

    evidence = source['spec'].get('repository') or {}
    repository = evidence.get('repository', '')
    with executor.store.connection() as db:
        staged = verified_on_staging(db, source)
        registered = db.execute("SELECT digest, status FROM templates WHERE name=? AND version=?",
                                (manifest['name'], manifest['version'])).fetchone()
        busy = db.execute("SELECT 1 FROM jobs WHERE server=? AND project=? AND status IN ('queued','dispatched','running','needs review')",
                          (server, project)).fetchone()
        planned = db.execute('SELECT id FROM production_releases WHERE lock=?', (f'{server}/{project}',)).fetchone()
        taken = [host for host in hostnames.values() if db.execute(
            f"SELECT 1 FROM instances WHERE hostnames LIKE ? AND status IN {applications.ACTIVE} AND id!=?",
            (f'%"{host}"%', (existing or {}).get('id', ''))).fetchone()]
    check('staging', staged, 'Ran healthy on staging' if staged else
          'The staging deployment of this commit has not succeeded. Deploy and verify it on staging first.')
    try:
        trusted = applications.trusted_policy(executor, repository)
        approved = repositories.policy_digest(trusted) == evidence.get('policy_digest')
    except ControlError:
        approved = False
    check('approval', approved, 'Repository approval and pinned workflow unchanged' if approved else
          'The repository approval was revoked or its workflow changed since this release was reviewed')
    immutable = registered is not None and tuple(registered) == (evidence.get('manifest_digest'), 'active')
    check('release', immutable, f'Immutable release {manifest["version"][:12]}, image {manifest["images"]["web"].split("@")[-1][:19]}'
          if immutable else 'The registered release does not match the reviewed manifest')
    ok, detail = data_ready(executor, manifest, server, project, existing)
    check('data', ok, detail)
    target = next((item for item in executor.fleet.servers() if item['host'] == server), None)
    capabilities = executor.fleet.capabilities(server)
    eligible = (target is not None and target['environment'] == 'production' and target['presence'] == 'online'
                and capabilities.get('repository_release') is True and not lifecycle.in_maintenance(executor, server)
                and bool(applications.address_of(executor, server)))
    check('server', eligible, f'{target["label"]} is an online production server that accepts reviewed releases'
          if eligible else 'Choose an online production server with a recorded public address whose agent enables '
                           'repository releases')
    if eligible:
        allowed = any(project.startswith(prefix) for prefix in capabilities.get('prefixes', []))
        registry = any(manifest['images']['web'].startswith(prefix) for prefix in capabilities.get('registries', []))
        check('policy', allowed and registry, 'Agent policy allows this project name and image registry' if allowed and registry
              else 'The agent policy does not allow this project name or image registry')
        if existing is None:
            room = capabilities.get('projects', 0) < capabilities.get('max_projects', 0)
            needed = memory_of(manifest, size)
            fits, detail = fits_on(capacity(executor, server), needed)
            check('capacity', room and fits, detail if room else 'The server has reached its packaged project limit')
    check('backups', backups_ready(executor), 'Off-host backups are configured' if backups_ready(executor) else
          'Set up off-host backups first: production is always protected')
    check('domains', not taken, 'Production hostnames are free' if not taken else 'Already used: ' + ', '.join(taken))
    check('exclusive', not busy and not planned, 'No other job or release is running for this application' if not (busy or planned)
          else 'Another job or release is in progress for this application')
    return checks


def data_ready(executor, manifest, server, project, existing):
    """Whether this release's data can be protected. A stateless release has none; one with data needs the server's
    off-host backups, and an update needs the application's backup repository and a release that keeps its data."""
    shape = appspec.summary(manifest)
    if not shape['stateful']:
        return True, 'Stateless web release: a rollback is an image swap'
    keeps = ', '.join(filter(None, [shape['database'], f'{len(shape["volumes"])} data volume(s)' if shape['volumes'] else '',
                                    'a background worker' if shape['worker'] else '']))
    if not executor.fleet.capabilities(server).get('backup'):
        return False, f'This release keeps data ({keeps}); the server’s agent policy needs off-host backups enabled first'
    if existing is None:
        return True, (f'Keeps data ({keeps}). Production starts with an empty database, never staging data, and is '
                      'backed up off-host from its first hour')
    try:
        package.compatible(lifecycle.template(executor, existing['template'], existing['version']), manifest)
    except ControlError as error:
        return False, str(error)
    if not shape['database'] and not shape['volumes']:
        return True, f'Keeps no data beyond {keeps}'
    if backups.repository_row(executor, existing['server'], existing['project']) is None:
        return False, 'This application has no off-host backup repository yet. Protect it on the Backups page first.'
    return True, (f'Keeps data ({keeps}). Before the migration a recovery point is taken and restored in an isolated '
                  'container; the agent takes another just before it stops the old release')


def stateful_update(manifest):
    return bool(manifest.get('database') or manifest['volumes'])


# Requests ---------------------------------------------------------------------------------------------------------

def staged_source(executor, instance_id):
    source = lifecycle.instance_row(executor, instance_id)
    if not source['spec'].get('repository') or source['spec'].get('production_release') or source['kind'] != 'development':
        raise ControlError('Promote a staged repository application')
    return source


def production_hostnames(request, slug):
    custom = text(request, 'domain', 200).lower().rstrip('.')
    automatic = namespace()
    hostnames = {}
    if automatic:
        hostnames['app'] = f'{slug}.{automatic}'
    if custom:
        if custom == staging_namespace() or custom.endswith('.' + staging_namespace()):
            raise ControlError('Production cannot use the automatic staging namespace')
        if not package.HOSTNAME.fullmatch(custom):
            raise ControlError('Enter the domain as a hostname, for example app.northwind.example')
        hostnames['custom' if automatic else 'app'] = custom
    if not hostnames:
        raise ControlError('Enter the production domain: no automatic production namespace is configured')
    if len(set(hostnames.values())) != len(hostnames):
        raise ControlError('Choose a custom domain different from the automatic name')
    return hostnames, 'managed' if automatic else 'manual'


def plan_view(executor, actor, operator, request):
    """What promoting this staged release would do, with every preflight result. Read-only."""
    if not operator:
        raise ControlError('Operator access is required')
    source = staged_source(executor, text(request, 'instance', 16, True))
    manifest = lifecycle.template(executor, source['template'], source['version'])
    repository = source['spec']['repository']['repository']
    existing = production_apps(executor, repository)
    servers = production_servers(executor)
    size = text(request, 'size', 10) or 'standard'
    needed = memory_of(manifest, size if size in package.SIZES else 'standard')
    target_id = text(request, 'target', 16)
    target = next((item for item in existing if item['id'] == target_id), None)
    server = target['server'] if target else text(request, 'server', 80) or recommend(servers, needed)
    slug = package.slugify(text(request, 'slug', 30) or source['project'].removeprefix('dev-'))
    project = target['project'] if target else 'app-' + slug
    checks, hostnames, mode = [], {}, ''
    if server:
        try:
            hostnames, mode = (target['hostnames'], target['spec']['deploy'].get('dns', 'manual')) if target else \
                production_hostnames(request, slug)
        except ControlError as error:
            checks.append({'key': 'domains', 'ok': False, 'detail': str(error)})
        checks = preflight(executor, source, manifest, server, project, hostnames, size, target) + checks
        _, missing = runtime_values(request, manifest, target)
        preview = request.get('preview') is True and not target
        checks.append({'key': 'variables', 'ok': not missing or preview,
                       'detail': 'Required runtime values are provided' if not missing else
                       ('Enter below when you confirm: ' if preview else
                        'Set on the production application first: ' if target else 'Enter: ') + ', '.join(missing)})
    return {'source': {'id': source['id'], 'project': source['project'], 'version': source['version'],
                       'repository': repository, 'run': source['spec']['repository'].get('run', 0)},
            'servers': servers, 'recommended': recommend(servers, needed), 'needed': needed, 'server': server,
            'project': project, 'slug': slug, 'hostnames': hostnames, 'dns': mode, 'size': size, 'existing': existing,
            'target': target_id if target else '', 'checks': checks, 'ready': bool(checks) and all(item['ok'] for item in checks),
            'namespace': namespace(), 'phrase': f'PROMOTE {project} {source["version"][:12]}', 'shape': appspec.summary(manifest),
            'variables': [{'name': name, 'label': entry.get('label', name), 'required': bool(entry.get('required')),
                           'secret': bool(entry.get('secret'))} for name, entry in manifest['env'].items() if entry.get('supply')]}


def runtime_values(request, manifest, existing=None):
    """Operator-supplied runtime values for a first release. Never stored by the controller in plain text: they are
    sealed to the production server's key. An update keeps the server's values; new required names are set first."""
    declared = {name: entry for name, entry in manifest['env'].items() if entry.get('supply')}
    values = {}
    for key, value in request.items():
        if key.startswith('env.') and isinstance(value, str) and value.strip():
            name = key[4:]
            if name not in declared or not applications.SECRET_NAME.fullmatch(name):
                raise ControlError(f'{name} is not a runtime variable this release declares')
            if not package.SAFE_VALUE.fullmatch(value.strip()):
                raise ControlError(f'The value for {name} contains unsupported characters')
            values[name] = value.strip()
    have = set(values) | set((existing or {}).get('spec', {}).get('secrets_set', []))
    missing = [entry.get('label', name) for name, entry in declared.items() if entry.get('required') and name not in have]
    return values, missing


def production_apps(executor, repository):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute(
            "SELECT * FROM instances WHERE kind='production' AND status IN ('provisioning','active','staged') "
            "AND spec LIKE ?", (f'%"production_release"%',))]
    out = []
    for row in rows:
        row['spec'], row['hostnames'] = json.loads(row['spec']), json.loads(row['hostnames'])
        if (row['spec'].get('repository') or {}).get('repository') == repository:
            out.append(row)
    return out


def promote(executor, actor, request):
    """Explicit staging-to-production promotion. Typed, preflighted, and holding the application's release lock."""
    view = plan_view(executor, actor, True, request)
    if str(request.get('confirmation', '')).strip() != view['phrase']:
        raise ControlError(f'Type {view["phrase"]} to promote')
    if not view['ready']:
        failed = [item['detail'] for item in view['checks'] if not item['ok']]
        raise ControlError('Preflight did not pass: ' + '; '.join(failed or ['choose a production server']))
    source = staged_source(executor, view['source']['id'])
    manifest = lifecycle.template(executor, source['template'], source['version'])
    target = next((item for item in view['existing'] if item['id'] == view['target']), None)
    kind = 'update' if target else 'first'
    if target and target['version'] == source['version']:
        raise ControlError(f'{target["project"]} already runs {source["version"][:12]}')
    if target and target['status'] != 'active':
        raise ControlError(f'{target["project"]} is {target["status"]}; finish its current release first')
    if target and package.upstream(manifest, {'project': 'x'}) != package.upstream(
            lifecycle.template(executor, target['template'], target['version']), {'project': 'x'}):
        raise ControlError('The new release listens on a different port. Release it as a new application.')
    release_id = secrets.token_hex(8)
    steps = KINDS['update-data' if kind == 'update' and stateful_update(manifest) else kind]
    plan = {'id': release_id, 'application': target['id'] if target else '', 'source': source['id'],
            'repository': view['source']['repository'], 'revision': source['version'],
            'manifest_digest': source['spec']['repository']['manifest_digest'], 'server': view['server'],
            'project': view['project'], 'hostnames': view['hostnames'], 'kind': kind, 'strategy': 'stop-first',
            'state': 'running', 'steps': [{'key': key, 'label': LABELS[key], 'status': 'pending', 'detail': ''} for key in steps],
            'generation': 0, 'job': '', 'previous': target['version'] if target else '', 'recovery_point': '',
            'lock': f'{view["server"]}/{view["project"]}', 'actor': actor, 'detail': '', 'created': now(), 'updated': now()}
    step(plan, 'preflight', 'done', f'{len(view["checks"])} checks passed', checks=view['checks'])
    with executor.store.connection(write=True) as db:
        try:
            insert(db, plan)
        except sqlite3.IntegrityError:
            raise ControlError('Another release is already in progress for this application') from None
        if kind == 'first':
            values, _ = runtime_values(request, manifest)
            plan['application'] = create_instance(executor, db, actor, plan, source, manifest, view, values)
            db.execute('UPDATE production_releases SET application=? WHERE id=?', (plan['application'], release_id))
        audit(executor, db, actor, plan, 'promotion requested',
              f'{kind} to {plan["server"]}/{plan["project"]} ({", ".join(sorted(view["hostnames"].values()))})')
    return {'release': release_id, 'application': plan['application'], 'kind': kind}


def insert(db, plan):
    db.execute('INSERT INTO production_releases (id, application, source, repository, revision, manifest_digest, server, project, '
               'hostnames, kind, strategy, state, steps, generation, job, previous, recovery_point, lock, actor, detail, created, '
               'updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (plan['id'], plan['application'], plan['source'], plan['repository'], plan['revision'], plan['manifest_digest'],
                plan['server'], plan['project'], json.dumps(plan['hostnames']), plan['kind'], plan['strategy'], plan['state'],
                json.dumps(plan['steps']), plan['generation'], plan['job'], plan['previous'], plan['recovery_point'], plan['lock'],
                plan['actor'], plan['detail'], plan['created'], plan['updated']))


def create_instance(executor, db, actor, plan, source, manifest, view, values):
    """The production instance, written in the same transaction as the plan that owns it. Provisioning is queued by the
    deployment pump, which checks the server again; the instance starts staged (no background jobs or email)."""
    instance_id, job = secrets.token_hex(8), secrets.token_hex(16)
    evidence = source['spec']['repository']
    spec = {'branding': {}, 'modules': [], 'gate': False, 'sample_data': False, 'login_email': f'owner@{plan["hostnames"]["app"]}',
            'gate_user': view['slug'][:24], 'category': 'app', 'repository': evidence,
            'releases': {manifest['version']: evidence}, 'production_release': plan['id'], 'promoted_from': source['id'],
            'deploy': {'size': view['size'], 'backups': 'daily', 'dns': view['dns'], 'environment': 'production'},
            'secrets_set': sorted(values)}
    if values:
        # Sealed to the production server's key for this provisioning job only; the controller cannot read it back.
        spec['supplied_sealed'] = lifecycle.seal_for(lifecycle.box_key(executor, plan['server']), values, job, 'supplied')
    if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (plan['server'], plan['project'])).fetchone():
        raise ControlError(f'{plan["project"]} already exists on {plan["server"]}. Choose another short name.')
    db.execute("INSERT INTO instances VALUES (?,?,?,?,'production',?,?,'provisioning',?,?,0,?,?,?,'')",
               (instance_id, source['customer'], plan['server'], plan['project'], manifest['name'], manifest['version'],
                json.dumps(plan['hostnames']), json.dumps(spec), now(), now(), job))
    deploy_id = applications.deployment(db, instance_id, 'deploy', ['provision', 'dns', 'https', 'backups'], actor,
                                        f'{manifest["title"]} {manifest["version"][:12]} promoted to production')
    db.execute('UPDATE deployments SET job=? WHERE id=?', (job, deploy_id))
    return instance_id


def rollback(executor, actor, request):
    """Return a production application to the release it ran before. Typed; a plan like any other release."""
    row = lifecycle.instance_row(executor, text(request, 'instance', 16, True))
    if not row['spec'].get('production_release') or row['status'] != 'active':
        raise ControlError('Roll back an active production release')
    history = row['spec'].get('production_history', [])
    previous = next((item for item in reversed(history) if item != row['version']), '')
    if not previous or previous not in row['spec'].get('releases', {}):
        raise ControlError('There is no earlier production release to return to')
    manifest = lifecycle.template(executor, row['template'], previous)
    running = lifecycle.template(executor, row['template'], row['version'])
    package.compatible(running, manifest)  # The agent refuses it too: a rollback never drops a database or volume.
    mode, point = rollback_mode(executor, row, running, request)
    phrase = rollback_phrase(row['project'], previous, running, mode, point)
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to roll back')
    evidence = row['spec']['releases'][previous]
    kind = 'rollback-restore' if mode == 'restore' else 'rollback'
    plan = {'id': secrets.token_hex(8), 'application': row['id'], 'source': row['spec'].get('promoted_from', ''),
            'repository': evidence['repository'], 'revision': previous, 'manifest_digest': evidence['manifest_digest'],
            'server': row['server'], 'project': row['project'], 'hostnames': row['hostnames'], 'kind': 'rollback',
            'strategy': 'stop-first', 'state': 'running',
            'steps': [{'key': key, 'label': LABELS[key], 'status': 'pending', 'detail': ''} for key in KINDS[kind]],
            'generation': 0, 'job': '', 'previous': row['version'], 'recovery_point': point, 'lock': f'{row["server"]}/{row["project"]}',
            'actor': actor, 'detail': '', 'created': now(), 'updated': now()}
    step(plan, 'preflight', 'done', f'Returning {row["version"][:12]} → {previous[:12]}, a release this application ran'
         + (f', then restoring recovery point {point[:8]}' if point else
            ', keeping the current data' if running.get('database') else ''))
    with executor.store.connection(write=True) as db:
        if db.execute("SELECT 1 FROM jobs WHERE server=? AND project=? AND status IN ('queued','dispatched','running','needs review')",
                      (row['server'], row['project'])).fetchone():
            raise ControlError('Another job is active for this application')
        try:
            insert(db, plan)
        except sqlite3.IntegrityError:
            raise ControlError('Another release is already in progress for this application') from None
        audit(executor, db, actor, plan, 'rollback requested', f'from {row["version"][:12]}')
    return {'release': plan['id']}


def rollback_mode(executor, row, running, request):
    """'image' keeps the data; 'restore' also brings back the recovery point taken just before the current release was
    installed. A release without a database has only the image rollback."""
    mode = text(request, 'mode', 10) or 'image'
    if mode not in ('image', 'restore'):
        raise ControlError('Choose to keep the data or to restore it')
    if mode == 'image':
        return mode, ''
    if not running.get('database') and not running['volumes']:
        raise ControlError('This release keeps no data to restore')
    point = row['spec'].get('release_points', {}).get(row['version'], '')
    known = {item['snapshot'] for item in backups.recovery_points(executor, row['server'], row['project'])}
    if not point or point not in known:
        raise ControlError('The recovery point taken before this release is not available. Restore a recovery point '
                           'from the Backups page instead.')
    if 'restore-offsite' not in executor.remote_actions(row['server'], row['project']):
        raise ControlError('The server’s local policy does not allow restores')
    return mode, point


def rollback_phrase(project, previous, running, mode, point):
    if mode == 'restore':
        return f'ROLL BACK {project} TO {previous[:12]} AND RESTORE {point[:8]}'
    if running.get('database'):
        return f'ROLL BACK {project} TO {previous[:12]} KEEPING DATA'
    return f'ROLL BACK {project} TO {previous[:12]}'


def resolve(executor, actor, request):
    """After a plan needed review, the operator records what they found and releases the lock. Nothing is re-run."""
    with executor.store.connection() as db:
        plan = load(db, text(request, 'release', 16, True))
    if plan['state'] != 'needs review':
        raise ControlError('Only a release that needs review can be resolved')
    phrase = f'RESOLVED {plan["project"]}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} after checking the server')
    note = text(request, 'note', 300, True)
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE production_releases SET lock=NULL, detail=?, updated=? WHERE id=? AND state=?',
                   (f'{plan["detail"]} Resolved by operator: {note}'[:600], now(), plan['id'], 'needs review'))
        audit(executor, db, actor, plan, 'resolved', note)
    return {'release': plan['id']}


# The pump ---------------------------------------------------------------------------------------------------------

def pump(executor):
    with executor.store.connection() as db:
        ids = [row[0] for row in db.execute("SELECT id FROM production_releases WHERE state='running' ORDER BY created")]
    for release_id in ids:
        try:
            with executor.store.connection() as db:
                plan = load(db, release_id)
            advance(executor, plan)
        except Stale:
            continue
        except ControlError as error:
            with executor.store.connection(write=True) as db:
                plan = load(db, release_id)
                if plan['state'] == 'running':
                    pending = current_step(plan)
                    if pending:
                        step(plan, pending['key'], 'failed', str(error))
                    save(db, plan, state='failed', detail=f'{error} Nothing further was changed by this release.')
                    audit(executor, db, 'system:release', plan, 'failed', str(error))


def job_of(db, job_id):
    return applications.job_status(db, job_id) if job_id else ('missing', '', {})


def stalled(plan):
    return plan['updated'] < now() - STALL


def advance(executor, plan):
    pending = current_step(plan)
    if pending is None:
        finish(executor, plan)
        return
    {'deploy': advance_deploy, 'activate': advance_activate, 'upgrade': advance_upgrade, 'verify': advance_verify,
     'revert': advance_upgrade, 'protect': advance_protect, 'restore': advance_restore}[pending['key']](executor, plan, pending)


def advance_deploy(executor, plan, pending):
    """Provision, DNS, HTTPS and health run in the existing deployment pipeline; the plan mirrors its outcome."""
    with executor.store.connection(write=True) as db:
        deployment = applications.current(db, plan['application'])
        if deployment is None:
            raise ControlError('The production deployment record is missing')
        steps = json.loads(deployment['steps'])
        summary = '; '.join(f'{item["key"]}: {item["status"]}' for item in steps)
        if deployment['status'] == 'succeeded':
            step(plan, 'deploy', 'done', summary)
            save(db, plan)
        elif deployment['status'] == 'failed':
            failed = next((item for item in steps if item['status'] == 'failed'), {})
            step(plan, 'deploy', 'failed', failed.get('detail', summary))
            instructions = ('The production instance was not activated: no traffic was moved from anything else. '
                            'Read the failed step, fix it (DNS record, certificate, health path) and promote again; '
                            'the staged instance can be archived from its page.')
            save(db, plan, state='failed', detail=f'{failed.get("key", "deploy")} failed: {failed.get("detail", "")} {instructions}')
            audit(executor, db, 'system:release', plan, 'failed', failed.get('key', 'deploy'))
        elif pending['status'] == 'pending' or pending['detail'] != summary:
            step(plan, 'deploy', 'running', summary)
            save(db, plan)


def job_id(plan, key, attempt=0):
    """Deterministic per plan, step and attempt: a pump that repeats after a crash finds the job it already queued
    instead of queueing a second one."""
    return hashlib.sha256(f'{plan["id"]}:{key}:{attempt}'.encode()).hexdigest()[:32]


def ensure_job(executor, plan, key, attempt, actor, action, args, detail):
    """Queue the step's job, or adopt it if it already exists. None while another job holds the project."""
    job = job_id(plan, key, attempt)
    with executor.store.connection() as db:
        if db.execute('SELECT 1 FROM jobs WHERE id=?', (job,)).fetchone():
            return job
    if executor.store.enqueue(actor, plan['server'], plan['project'], action, args, detail, job) is not None:
        return job
    with executor.store.connection() as db:
        return job if db.execute('SELECT 1 FROM jobs WHERE id=?', (job,)).fetchone() else None


def record_history(db, plan, kind, actor, detail, job):
    if not db.execute('SELECT 1 FROM deployments WHERE job=?', (job,)).fetchone():
        applications.history(db, plan['application'], kind, actor, detail, job)


def advance_activate(executor, plan, pending):
    if not plan['job']:
        with executor.store.connection() as db:
            row = db.execute('SELECT status FROM instances WHERE id=?', (plan['application'],)).fetchone()
        if row is not None and row['status'] == 'active' and plan['kind'] == 'rollback':
            with executor.store.connection(write=True) as db:
                step(plan, 'activate', 'done', 'Already active after the restore')
                save(db, plan)
            return
        if row is None or row['status'] != 'staged':
            raise ControlError('The production instance is not staged and ready to activate')
        # The same agent go-live a packaged production CRM uses: background jobs, email and webhooks on.
        job = ensure_job(executor, plan, 'activate', 0, plan['actor'], 'go-live', {}, 'Activating the release')
        if job is None:
            return
        with executor.store.connection(write=True) as db:
            record_history(db, plan, 'go-live', plan['actor'], 'Production release activated', job)
            step(plan, 'activate', 'running', 'Turning on background jobs, email and webhooks')
            save(db, plan, job=job)
        return
    with executor.store.connection(write=True) as db:
        status, detail, _ = job_of(db, plan['job'])
        if status == 'succeeded':
            step(plan, 'activate', 'done', detail)
            save(db, plan, job='')
        elif status in ('failed', 'needs review', 'interrupted', 'cancelled'):
            step(plan, 'activate', 'failed', detail)
            save(db, plan, state='needs review' if status != 'failed' else 'failed',
                 detail=f'Activation {status}: {detail}. The instance serves traffic staged (no background jobs). '
                        'Check it, then use Go live on its page or archive it.')
        elif stalled(plan):
            step(plan, 'activate', 'failed', 'The agent has not reported')
            save(db, plan, state='needs review', detail='The activation did not report back. Check the server before acting.')


def advance_upgrade(executor, plan, pending):
    """Stop-first replacement through the agent's fail-closed upgrade. The new release starts, or the old one is restored
    byte for byte, or the project is blocked; the controller never guesses which."""
    target = plan['previous'] if pending['key'] == 'revert' else plan['revision']
    rollback = pending['key'] == 'revert' or plan['kind'] == 'rollback'
    verb = 'Rolling back' if rollback else 'Releasing'
    if not plan['job']:
        with executor.store.connection() as db:
            app = db.execute('SELECT template, version, status FROM instances WHERE id=?', (plan['application'],)).fetchone()
        if app is None or app['status'] != 'active':
            raise ControlError('The production application is no longer active')
        manifest = lifecycle.template(executor, app['template'], target)
        job = ensure_job(executor, plan, pending['key'], 0, plan['actor'], 'upgrade', {'manifest': manifest, 'rollback': rollback},
                         f'{verb} {app["version"][:12]} → {target[:12]}')
        if job is None:
            return  # Another job holds the project; the next pump tries again.
        with executor.store.connection(write=True) as db:
            record_history(db, plan, 'rollback' if rollback else 'update', plan['actor'], f'{app["version"]} → {target}', job)
            step(plan, pending['key'], 'running', f'{verb} to {target[:12]}, stop-first')
            save(db, plan, job=job)
        return
    with executor.store.connection(write=True) as db:
        status, detail, _ = job_of(db, plan['job'])
        if status in ('queued', 'dispatched', 'running') and not stalled(plan):
            return
        if status == 'succeeded':
            point = db.execute("SELECT snapshot FROM backups WHERE job=? AND server=? AND project=? ORDER BY created DESC LIMIT 1",
                               (plan['job'], plan['server'], plan['project'])).fetchone()
            if point and plan['kind'] == 'update':
                plan['recovery_point'] = point['snapshot']  # Taken by the agent just before it stopped the old release.
            step(plan, pending['key'], 'done', detail + (f' Pre-update recovery point {point["snapshot"][:8]}.' if point else ''))
            if pending['key'] == 'revert':
                remember(db, plan, target)
                save(db, plan, job='', state='rolled back',
                     detail=f'{plan["revision"][:12]} was not healthy, so {target[:12]} was restored and verified to start.')
                audit(executor, db, 'system:release', plan, 'rolled back automatically', f'to {target[:12]}')
            else:
                save(db, plan, job='')
            return
        if status == 'failed' and 'is running again' in detail:
            step(plan, pending['key'], 'failed', detail)
            save(db, plan, job='', state='failed',
                 detail=f'The agent could not start {target[:12]} and restored the previous release, verified: {detail}')
        else:
            step(plan, pending['key'], 'failed', detail or 'The agent has not reported')
            point = plan['recovery_point'] or next((item.get('snapshot', '') for item in plan['steps'] if item['key'] == 'protect'), '')
            save(db, plan, job='', state='needs review',
                 detail=f'The replacement ended {status if status != "running" else "without a report"}: {detail}. The project '
                        'may be blocked by the agent recovery gate. Check it on the server; nothing is retried automatically.'
                        + (f' Recovery point {point[:8]} holds the data from before this release.' if point else ''))
        audit(executor, db, 'system:release', plan, 'upgrade ' + status, detail[:120])


def advance_protect(executor, plan, pending):
    """A fresh off-host recovery point, restored in an isolated container and checked, before anything changes."""
    snapshot = pending.get('snapshot', '')
    if not plan['job']:
        if snapshot:
            job = ensure_job(executor, plan, 'protect', 1, plan['actor'], 'restore-test', {'snapshot': snapshot},
                             f'Proving recovery point {snapshot[:8]} restores')
            message = f'Restoring recovery point {snapshot[:8]} in an isolated container'
        else:
            job = ensure_job(executor, plan, 'protect', 0, plan['actor'], 'backup-offsite', {'kind': 'pre-migration'},
                             'Recovery point before the release')
            message = 'Taking an off-host recovery point'
        if job is None:
            return
        with executor.store.connection(write=True) as db:
            step(plan, 'protect', 'running', message, **({'snapshot': snapshot} if snapshot else {}))
            save(db, plan, job=job)
        return
    with executor.store.connection(write=True) as db:
        status, detail, result = job_of(db, plan['job'])
        if status in ('queued', 'dispatched', 'running') and not stalled(plan):
            return
        if status == 'succeeded' and not snapshot:
            taken = str(result.get('snapshot', ''))
            known = db.execute('SELECT 1 FROM backups WHERE snapshot=? AND server=? AND project=?',
                               (taken, plan['server'], plan['project'])).fetchone()
            if not taken or not known:
                step(plan, 'protect', 'failed', 'The backup did not report a recovery point')
                save(db, plan, job='', state='failed', detail='The pre-release backup did not record a recovery point. '
                     'Nothing was changed; check the Backups page, then promote again.')
                return
            step(plan, 'protect', 'running', f'Recovery point {taken[:8]} taken; proving it restores', snapshot=taken)
            save(db, plan, job='')
            return
        tested = db.execute('SELECT status FROM restore_tests WHERE job=?', (plan['job'],)).fetchone() if snapshot else None
        if status == 'succeeded' and tested and tested['status'] == 'passed':
            step(plan, 'protect', 'done', f'Recovery point {snapshot[:8]} restored and checked in an isolated container')
            save(db, plan, job='', recovery_point=snapshot)
            return
        what = 'restore test' if snapshot else 'backup'
        step(plan, 'protect', 'failed', f'The {what} ended {status}: {detail}')
        save(db, plan, job='', state='failed' if status in ('failed', 'succeeded') else 'needs review',
             detail=f'The pre-release {what} did not pass ({status}: {detail}). Nothing was changed: the current release '
                    'keeps running. Fix the backup, then promote again.')
        audit(executor, db, 'system:release', plan, f'{what} {status}', detail[:120])


def advance_restore(executor, plan, pending):
    """The in-place restore of the pre-update point: staged beside the live data, swapped, checked, started staged.
    The agent takes a pre-restore point first, so this step can itself be undone from the Backups page."""
    if not plan['job']:
        job = ensure_job(executor, plan, 'restore', 0, plan['actor'], 'restore-offsite', {'snapshot': plan['recovery_point']},
                         f'Restoring recovery point {plan["recovery_point"][:8]}')
        if job is None:
            return
        with executor.store.connection(write=True) as db:
            step(plan, 'restore', 'running', f'Restoring recovery point {plan["recovery_point"][:8]}')
            save(db, plan, job=job)
        return
    with executor.store.connection(write=True) as db:
        status, detail, _ = job_of(db, plan['job'])
        if status in ('queued', 'dispatched', 'running') and not stalled(plan):
            return
        if status == 'succeeded':
            step(plan, 'restore', 'done', detail)
            save(db, plan, job='')
            return
        step(plan, 'restore', 'failed', detail or 'The agent has not reported')
        save(db, plan, job='', state='needs review' if status != 'failed' else 'failed',
             detail=f'The restore ended {status}: {detail}. {plan["revision"][:12]} runs on the data it had; the agent '
                    'kept a pre-restore recovery point. Check the Backups page before acting.')
        audit(executor, db, 'system:release', plan, 'restore ' + status, detail[:120])


def advance_verify(executor, plan, pending):
    attempts = pending.get('attempts', 0)
    if not plan['job']:
        if attempts and pending.get('at', 0) > now() - HEALTH_SPACING:
            return
        job = ensure_job(executor, plan, 'verify', attempts + 1, 'system:release', 'health-check', {},
                         'Checking HTTPS and health after the release')
        if job is None:
            return
        with executor.store.connection(write=True) as db:
            step(plan, 'verify', 'running', 'Checking HTTPS and the health path from the server', attempts=attempts + 1)
            save(db, plan, job=job)
        return
    with executor.store.connection(write=True) as db:
        status, detail, result = job_of(db, plan['job'])
        if status in ('queued', 'dispatched', 'running'):
            return
        probes = result.get('hosts', {})
        healthy = status == 'succeeded' and result.get('healthy') and set(probes) == set(plan['hostnames'].values()) and all(
            (probe.get('certificate') == 'public' or host.endswith('.test') and probe.get('certificate') == 'internal')
            and 200 <= int(probe.get('status') or 0) < 400 for host, probe in probes.items())
        if healthy:
            step(plan, 'verify', 'done', detail, checks=probes)
            remember(db, plan, plan['revision'])
            save(db, plan, job='')
            return
        step(plan, 'verify', 'running', f'Check {attempts} of {HEALTH_ATTEMPTS}: {detail or status}', checks=probes,
             attempts=attempts)
        if attempts < HEALTH_ATTEMPTS:
            save(db, plan, job='')
            return
        step(plan, 'verify', 'failed', f'Not healthy after {HEALTH_ATTEMPTS} checks: {detail or status}')
        app = db.execute('SELECT template FROM instances WHERE id=?', (plan['application'],)).fetchone()
        migrated = plan['kind'] == 'update' and bool(lifecycle.template(executor, app['template'], plan['revision']).get('database'))
        if migrated:
            # Not rolled back automatically: the older image may not run on the migrated schema, and a restore loses data.
            save(db, plan, job='', state='failed',
                 detail=f'{plan["revision"][:12]} is not healthy after its migration, so it was not rolled back automatically: '
                        f'the database may already have the new schema. Fix forward with a new release; or roll back to '
                        f'{plan["previous"][:12]} keeping the data, if that release works with the new schema; or roll back '
                        f'and restore recovery point {(plan["recovery_point"] or "?")[:8]}, which loses changes made since.')
            audit(executor, db, 'system:release', plan, 'health failed', 'after migration; operator decides')
            return
        if plan['kind'] == 'update':
            plan['steps'].append({'key': 'revert', 'label': LABELS['revert'], 'status': 'pending', 'detail': ''})
            save(db, plan, job='', detail=f'{plan["revision"][:12]} failed its health checks; restoring {plan["previous"][:12]}')
            audit(executor, db, 'system:release', plan, 'health failed', 'automatic rollback')
        else:
            save(db, plan, job='', state='needs review',
                 detail='The rolled-back release is not healthy either. Check the server and its logs.')


def remember(db, plan, revision):
    """The application's own production history: what rollback may return to."""
    row = db.execute('SELECT spec FROM instances WHERE id=?', (plan['application'],)).fetchone()
    spec = json.loads(row['spec'])
    history = [item for item in spec.get('production_history', []) if item != revision] + [revision]
    spec['production_history'] = history[-20:]
    if revision not in spec.get('releases', {}):
        source = db.execute('SELECT spec FROM instances WHERE id=?', (plan['source'],)).fetchone()
        evidence = (json.loads(source['spec']).get('releases', {}) if source else {}).get(revision)
        if evidence:
            spec.setdefault('releases', {})[revision] = evidence
    if revision in spec.get('releases', {}):
        spec['repository'] = spec['releases'][revision]
    spec['production_release'] = plan['id']
    if plan['kind'] == 'update' and revision == plan['revision'] and plan['recovery_point']:
        # The data as it was before this release was installed: what "roll back and restore" brings back.
        points = {**spec.get('release_points', {}), revision: plan['recovery_point']}
        spec['release_points'] = dict(list(points.items())[-20:])
    db.execute('UPDATE instances SET spec=?, updated=? WHERE id=?', (json.dumps(spec), now(), plan['application']))


def finish(executor, plan):
    with executor.store.connection(write=True) as db:
        if plan['kind'] == 'first':
            remember(db, plan, plan['revision'])
        save(db, plan, state='active', detail=f'{plan["revision"][:12]} is live on {plan["server"]}')
        audit(executor, db, 'system:release', plan, 'active', f'on {plan["server"]}')


# Views ------------------------------------------------------------------------------------------------------------

def releases_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM production_releases ORDER BY created DESC LIMIT 100')]
    for row in rows:
        row['steps'], row['hostnames'] = json.loads(row['steps']), json.loads(row['hostnames'])
        if not operator:
            row['actor'] = ''
        row.pop('lock', None)
    return {'releases': rows, 'servers': production_servers(executor), 'namespace': namespace()}


def release_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        plan = load(db, text(request, 'release', 16, True))
    if not operator:
        plan['actor'] = ''
    plan.pop('lock', None)
    return {'release': plan}


def install(executor, state_dir):
    executor.views.update(releases=releases_view, release=release_view, release_plan=plan_view)
    executor.operator_routes.update({'release-promote': promote, 'release-rollback': rollback, 'release-resolve': resolve})
    executor.pumps.append(pump)
