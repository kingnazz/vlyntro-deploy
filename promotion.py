"""Guided Promote to Production: a staged plan from a sold demo to a dedicated production instance.

Agent stages run automatically one after another. Operator inputs (what
moves, which domains) and approval gates (go live, retire the demo,
rollback) wait for an explicit action with typed confirmation. Nothing here
writes DNS: the domain stage tells the operator which records to create and
waits until the destination server resolves them to itself.
"""
import json
import secrets
import time

import lifecycle
import package
from control import ControlError

STAGES = [
    ('readiness', 'Readiness checks', 'check'),
    ('selection', 'Choose what moves', 'input'),
    ('export', 'Export approved data from the demo', 'job'),
    ('transfer-out', 'Encrypt and send to the new server', 'job'),
    ('provision', 'Create the production instance', 'job'),
    ('transfer-in', 'Receive and verify every file', 'job'),
    ('import', 'Import into production', 'job'),
    ('verify', 'Verify the application', 'job'),
    ('domain', 'Customer domain and HTTPS', 'input'),
    ('go-live', 'Go live', 'approval'),
    ('retire-demo', 'Retire the demo', 'approval'),
    ('operate', 'Hand over to monitoring and backups', 'check'),
]
SELECTIVE_ONLY = {'export', 'transfer-out', 'transfer-in', 'import'}
ROLLBACK_WINDOW = 14 * 86400


def now():
    return int(time.time())


def load(db, plan_id):
    row = db.execute('SELECT * FROM promotions WHERE id=?', (plan_id,)).fetchone()
    if row is None:
        raise ControlError('Promotion plan not found')
    plan = dict(row)
    plan['stages'], plan['data'] = json.loads(plan['stages']), json.loads(plan['data'])
    return plan


def save(db, plan):
    db.execute('UPDATE promotions SET stages=?, data=?, status=?, updated=? WHERE id=?',
               (json.dumps(plan['stages']), json.dumps(plan['data']), plan['status'], now(), plan['id']))


def stage(plan, key):
    return next(item for item in plan['stages'] if item['key'] == key)


def current(plan):
    return next((item for item in plan['stages'] if item['status'] not in ('done', 'skipped')), None)


def mark(plan, key, status, detail='', **evidence):
    item = stage(plan, key)
    item.update(status=status, detail=detail[:400], at=now())
    if evidence:
        item.setdefault('evidence', {}).update(evidence)


def readiness(executor, plan, override=''):
    """Checks that must pass before anything moves. Returns (problems, warnings)."""
    data, problems, warnings = plan['data'], [], []
    record = lifecycle.customer(executor, plan['customer'])
    if record['stage'] not in lifecycle.SALE_CLOSED:
        (warnings if override else problems).append(
            f'The customer is at “{record["stage"]}”. Promotion normally follows a won or paid deal.'
            + (f' Override recorded: {override}' if override else ''))
    source = lifecycle.instance_row(executor, data['source_instance'])
    if source['status'] not in ('active', 'suspended'):
        problems.append(f'The demo is {source["status"]}.')
    servers = {row['host']: row for row in executor.fleet.servers()}
    destination = servers.get(plan['destination_server'])
    capabilities = executor.fleet.capabilities(plan['destination_server'])
    if destination is None or destination['presence'] != 'online':
        problems.append('The destination server must be enrolled and online.')
    elif lifecycle.in_maintenance(executor, plan['destination_server']):
        problems.append('The destination server is in maintenance.')
    elif not capabilities.get('packages') or not capabilities.get('proxy'):
        problems.append('The destination server must have packaged instances and the managed proxy enabled.')
    if plan['destination_server'] == source['server']:
        warnings.append('Production will share the demo host. A dedicated server is recommended for customer production.')
    manifest = lifecycle.template(executor, source['template'], source['version'])
    if plan['mode'] not in manifest['promotion']['modes']:
        problems.append(f'{manifest["title"]} does not support {plan["mode"]} promotion.')
    snapshot = executor.fleet.snapshot(plan['destination_server'])[0] or {}
    resources = snapshot.get('resources', {})
    needed = sum((service.get('resources', {}).get('production') or {}).get('mem_limit') or 256 * 1024 ** 2
                 for service in manifest['services'].values()) + 256 * 1024 ** 2
    free = (resources.get('memory_total') or 0) - (resources.get('memory_used') or 0)
    if resources and free < needed:
        problems.append(f'The destination has {free // 1024 ** 2} MiB free; production needs about {needed // 1024 ** 2} MiB.')
    with executor.store.connection() as db:
        if db.execute('SELECT 1 FROM instances WHERE server=? AND project=?', (plan['destination_server'],
                                                                             plan['destination_project'])).fetchone():
            problems.append(f'{plan["destination_project"]} already exists on the destination.')
    if not destination or not destination.get('hostname') and not destination.get('address'):
        warnings.append('Record the destination’s public address so DNS can be verified automatically.')
    return problems, warnings


def start(executor, actor, request):
    text = lambda key, limit=200: lifecycle.text(request, key, limit)
    source = lifecycle.instance_row(executor, text('instance', 16))
    if source['kind'] != 'demo':
        raise ControlError('Start a promotion from a demo')
    record = lifecycle.customer(executor, source['customer'])
    destination = text('server', 63)
    if not destination:
        raise ControlError('Choose the destination server')
    owner = text('owner_email', 120) or record['email']
    if not lifecycle.EMAIL.fullmatch(owner or ''):
        raise ControlError('Enter the customer administrator’s email for the production login')
    mode = text('mode', 12) or 'clean'
    if mode not in ('clean', 'selective'):
        raise ControlError('Choose clean or selective promotion')
    project = 'crm-' + source['project'].removeprefix('demo-')
    plan = {'id': secrets.token_hex(8), 'customer': source['customer'], 'destination_server': destination,
            'destination_project': project, 'mode': mode, 'status': 'in progress',
            'stages': [{'key': key, 'label': label, 'kind': kind,
                        'status': 'skipped' if mode == 'clean' and key in SELECTIVE_ONLY else 'pending'}
                       for key, label, kind in STAGES],
            'data': {'source_instance': source['id'], 'source_server': source['server'], 'source_project': source['project'],
                     'template': source['template'], 'version': source['version'], 'owner_email': owner,
                     'override': text('override', 200)}}
    problems, warnings = readiness(executor, plan, plan['data']['override'])
    if problems:
        raise ControlError(' '.join(problems))
    mark(plan, 'readiness', 'done', 'All readiness checks passed', warnings=warnings)
    with executor.store.connection(write=True) as db:
        if db.execute("SELECT 1 FROM promotions WHERE customer=? AND status='in progress'", (plan['customer'],)).fetchone():
            raise ControlError('A promotion is already in progress for this customer')
        db.execute('INSERT INTO promotions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                   (plan['id'], plan['customer'], source['id'], destination, project, mode, plan['status'],
                    json.dumps(plan['stages']), json.dumps(plan['data']), actor, now(), now()))
        lifecycle.advance(db, executor, plan['customer'], 'onboarding', 'system:promotion', 'Promotion started')
        lifecycle.audit(executor, db, actor, destination, project, 'promotion', 'started', f'{mode} from {source["project"]}')
    return plan['id']


class NotYet(ControlError):
    """The destination has not reported the new project yet; the pump retries, operators try again shortly."""


def enqueue(executor, plan, key, actor, server, project, action, args, detail, job=None):
    spec = executor.job_actions.get(action, {})
    if not spec.get('capability') and action not in executor.remote_actions(server, project):
        raise NotYet(f'{server} has not reported {project} yet. Try again in a minute.')
    job = executor.store.enqueue(actor, server, project, action, args, detail, job)
    if job is None:
        raise ControlError('Another job is active for that project; wait for it to finish')
    with executor.store.connection(write=True) as db:
        fresh = load(db, plan['id'])
        mark(fresh, key, 'running', detail)
        stage(fresh, key)['job'] = job
        save(db, fresh)
    return job


def run_stage(executor, plan, actor):
    """Start the next automated stage, if the plan is waiting on one."""
    item = current(plan)
    if item is None or item['status'] != 'pending' or item['kind'] != 'job':
        return False
    data = plan['data']
    source, target = (data['source_server'], data['source_project']), (plan['destination_server'], plan['destination_project'])
    key = item['key']
    if key == 'export':
        enqueue(executor, plan, key, actor, *source, 'job', {'name': 'export', 'scopes': data['scopes']}, 'Exporting approved data')
    elif key == 'transfer-out':
        with executor.store.connection(write=True) as db:
            transfer = executor.relay.create(db, data['source_server'], [plan['destination_server']])
            fresh = load(db, plan['id'])
            fresh['data']['transfer'] = {'key': transfer}
            save(db, fresh)
        recipients = [lifecycle.box_key(executor, plan['destination_server'])]
        if lifecycle.setting_recovery(executor):
            recipients.append(lifecycle.setting_recovery(executor))
        try:
            enqueue(executor, plan, key, actor, *source, 'transfer-out',
                    {'volume': 'vlyntro-transfer', 'key': transfer, 'recipients': recipients}, 'Encrypting and sending')
        except ControlError:
            # The pump retries every second; an unused reservation would otherwise fill the relay within seconds.
            with executor.store.connection(write=True) as db:
                executor.relay.discard(db, transfer)
            raise
    elif key == 'provision':
        manifest = lifecycle.template(executor, data['template'], data['version'])
        demo = lifecycle.instance_row(executor, data['source_instance'])
        instance = package.check_instance(manifest, {'profile': 'production', 'project': plan['destination_project'],
                                                     'activation': 'staged', 'branding': demo['spec'].get('branding', {}),
                                                     'modules': demo['spec'].get('modules', []), 'hostnames': {}})
        login = {'email': data['owner_email'], 'password': secrets.token_urlsafe(18), 'gate_user': 'owner'}
        job = secrets.token_hex(16)
        sealed = lifecycle.seal_for(lifecycle.box_key(executor, plan['destination_server']), login, job, 'login')
        instance_id = secrets.token_hex(8)
        with executor.store.connection(write=True) as db:
            # A retry after a failed provision replaces that attempt's row instead of colliding with it.
            db.execute("DELETE FROM instances WHERE server=? AND project=? AND kind='production' AND status='failed'", target)
            db.execute("INSERT INTO instances VALUES (?,?,?,?,'production',?,?,'provisioning','{}',?,0,?,?,?,'')",
                       (instance_id, plan['customer'], *target, manifest['name'], manifest['version'],
                        json.dumps({'branding': instance['branding'], 'modules': instance['modules'], 'gate': False,
                                    'login_email': data['owner_email'], 'promotion': plan['id']}), now(), now(), job))
            lifecycle.stash(db, instance_id, 'production owner login', login, actor, executor.fleet.identity.box_public)
            fresh = load(db, plan['id'])
            fresh['data']['production_instance'] = instance_id
            save(db, fresh)
        enqueue(executor, plan, key, actor, *target, 'provision',
                {'manifest': manifest, 'instance': instance, 'login': sealed, 'gate': False, 'sample_data': False},
                'Creating the staged production instance', job)
    elif key == 'transfer-in':
        transfer = data['transfer']
        enqueue(executor, plan, key, actor, *target, 'transfer-in',
                {'volume': 'vlyntro-transfer', 'key': transfer['key'], 'cipher_sha256': transfer['cipher_sha256'],
                 'plain_sha256': transfer['plain_sha256'], 'files': transfer['files'], 'source_project': data['source_project']},
                'Receiving and verifying')
    elif key == 'import':
        enqueue(executor, plan, key, actor, *target, 'job', {'name': 'import'}, 'Importing into production')
    elif key == 'verify':
        manifest = lifecycle.template(executor, data['template'], data['version'])
        if 'verify' not in manifest['jobs']:
            with executor.store.connection(write=True) as db:
                fresh = load(db, plan['id'])
                mark(fresh, key, 'done', 'The package has no verify job; health checks passed during provisioning')
                save(db, fresh)
            return True
        enqueue(executor, plan, key, actor, *target, 'job', {'name': 'verify'}, 'Verifying the application')
    return True


def observe(db, job, status, result):
    """Record the outcome of any job that belongs to a promotion stage."""
    for row in db.execute("SELECT id FROM promotions WHERE status='in progress'").fetchall():
        plan = load(db, row['id'])
        # A stage the sweep failed as "needs review" still completes if the agent later reports success.
        item = next((entry for entry in plan['stages'] if entry.get('job') == job['id']
                     and (entry['status'] == 'running' or (entry['status'] == 'failed' and status == 'succeeded'))), None)
        if item is None:
            continue
        output = (result or {}).get('output', {})
        if status != 'succeeded':
            mark(plan, item['key'], 'failed', f'{status}: ' + ((db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],))
                                                                 .fetchone() or [''])[0] or 'see the job log'))
        elif item['key'] == 'selection':
            plan['data']['preview'] = output.get('counts', {})
            mark(plan, 'selection', 'waiting', 'Review the counts and confirm', counts=output.get('counts', {}))
        elif item['key'] == 'export':
            plan['data']['export_counts'] = output.get('counts', {})
            mark(plan, 'export', 'done', 'Exported ' + summary(output.get('counts', {})), counts=output.get('counts', {}))
        elif item['key'] == 'transfer-out':
            plan['data']['transfer'].update({k: result.get(k) for k in ('files', 'plain_sha256', 'cipher_sha256', 'cipher_bytes')})
            mark(plan, 'transfer-out', 'done', result.get('detail', ''), cipher_sha256=result.get('cipher_sha256'))
        elif item['key'] == 'import':
            exported = {k: v for k, v in plan['data'].get('export_counts', {}).items() if k != 'excluded_synthetic'}
            imported = output.get('counts', {})
            if exported != imported:
                mark(plan, 'import', 'failed', f'Imported counts {imported} do not match exported {exported}')
            else:
                mark(plan, 'import', 'done', 'Counts match: ' + summary(imported), counts=imported)
        elif item['key'] == 'verify':
            mark(plan, 'verify', 'done', 'All application checks passed', checks=output.get('checks', []))
        elif item['key'] == 'domain':
            if result.get('dns'):
                plan['data']['dns'] = result['dns']
                ready = bool(result.get('ready'))
                mark(plan, 'domain', 'running' if ready else 'waiting',
                     ('DNS verified. ' if ready else 'Waiting for DNS. ') + result.get('detail', ''), dns=result['dns'])
                item['dns_ready'] = ready
                item.pop('job', None)
            else:
                mark(plan, 'domain', 'done', 'Route and HTTPS active for ' + ', '.join(sorted(plan['data']['hostnames'].values())))
        elif item['key'] == 'go-live':
            mark(plan, 'go-live', 'done', 'Outbound delivery and background jobs enabled')
        elif item['key'] == 'retire-demo':
            mark(plan, 'retire-demo', 'done', 'The demo shows a paused notice and is kept for the rollback window')
        else:
            mark(plan, item['key'], 'done', result.get('detail', '') if isinstance(result, dict) else '')
        save(db, plan)


def summary(counts):
    return ', '.join(f'{value} {key}' for key, value in counts.items()) or 'nothing'


def pump(executor):
    """Advance automated stages and finish the plan. Called from the controller loop."""
    with executor.store.connection() as db:
        plans = [row['id'] for row in db.execute("SELECT id FROM promotions WHERE status='in progress'")]
    for plan_id in plans:
        with executor.store.connection() as db:
            plan = load(db, plan_id)
        item = current(plan)
        if item is None:
            continue
        if item['status'] == 'failed':
            continue
        if item['key'] == 'operate' and item['status'] == 'pending':
            finish(executor, plan)
            continue
        if item['key'] == 'domain' and item['status'] == 'running' and item.get('dns_ready') and not item.get('job'):
            try:
                route_domain(executor, plan, plan.get('actor', 'system:promotion'))
            except NotYet:
                pass
            continue
        if item['kind'] == 'job' and item['status'] == 'pending':
            try:
                run_stage(executor, plan, owner(plan))
            except NotYet:
                continue


def owner(plan):
    return plan.get('actor') if not str(plan.get('actor', '')).startswith('system') else 'system:promotion'


def select(executor, actor, request):
    """Operator input: confirm the data selection (clean mode needs no input beyond confirmation)."""
    with executor.store.connection() as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
    item = current(plan)
    if item is None or item['key'] != 'selection':
        raise ControlError('The plan is not waiting for a data selection')
    if plan['mode'] == 'clean':
        with executor.store.connection(write=True) as db:
            fresh = load(db, plan['id'])
            mark(fresh, 'selection', 'done', 'Clean production: configuration from the package only, no demo records')
            fresh['data']['scopes'] = []
            save(db, fresh)
        return plan['id']
    scopes = [scope for scope in ('configuration', 'customer') if request.get(f'scope.{scope}') in ('on', 'true', True)]
    if 'configuration' not in scopes:
        raise ControlError('Configuration is always carried over in a selective promotion')
    preview = request.get('confirm') not in ('on', 'true', True)
    with executor.store.connection(write=True) as db:
        fresh = load(db, plan['id'])
        fresh['data']['scopes'] = scopes
        counted = stage(fresh, 'selection')['status'] == 'waiting' and 'preview' in fresh['data']
        if not preview and fresh['data'].get('preview_scopes') == scopes and counted:
            mark(fresh, 'selection', 'done', 'Approved: ' + ', '.join(scopes) + '. Synthetic demo records are always excluded.')
            lifecycle.audit(executor, db, actor, plan['destination_server'], plan['destination_project'], 'promotion',
                            'data approved', ', '.join(scopes))
            save(db, fresh)
            return plan['id']
        if not preview:
            raise ControlError('Count what would move with this selection first, then approve it')
        fresh['data']['preview_scopes'] = scopes
        fresh['data'].pop('preview', None)
        save(db, fresh)
    data = plan['data']
    enqueue(executor, plan, 'selection', actor, data['source_server'], data['source_project'], 'job',
            {'name': 'export', 'scopes': scopes, 'dry_run': True}, 'Counting what would move')
    return plan['id']


def domain(executor, actor, request):
    """Operator input: customer hostnames. The destination checks DNS before the route is enabled."""
    with executor.store.connection() as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
    item = current(plan)
    if item is None or item['key'] != 'domain':
        raise ControlError('The plan is not at the domain stage')
    manifest = lifecycle.template(executor, plan['data']['template'], plan['data']['version'])
    hostnames = {role: lifecycle.text(request, f'host.{role}', 253).lower() for role in manifest['public']['roles']}
    hostnames = {role: host for role, host in hostnames.items() if host}
    if manifest['public']['primary'] not in hostnames:
        raise ControlError('Enter at least the main application hostname')
    package.check_instance(manifest, {'profile': 'production', 'project': plan['destination_project'], 'hostnames': hostnames})
    server = next(row for row in executor.fleet.servers() if row['host'] == plan['destination_server'])
    expected = [address for address in (server.get('address'),) if address]
    if not expected:
        raise ControlError('Record the destination server’s public IP address in its registration first')
    override = lifecycle.text(request, 'dns_override', 200)
    with executor.store.connection(write=True) as db:
        fresh = load(db, plan['id'])
        fresh['data'].update(hostnames=hostnames, expected=expected)
        if override:
            mark(fresh, 'domain', 'running', 'DNS check overridden: ' + override)
            stage(fresh, 'domain')['dns_ready'] = True
            lifecycle.audit(executor, db, actor, plan['destination_server'], plan['destination_project'], 'promotion',
                            'dns override', override)
        save(db, fresh)
    if override:
        return plan['id']
    data = load_fresh(executor, plan['id'])
    enqueue(executor, data, 'domain', actor, plan['destination_server'], plan['destination_project'], 'dns-check',
            {'hostnames': sorted(set(hostnames.values())), 'expected': expected}, 'Checking DNS from the destination')
    return plan['id']


def load_fresh(executor, plan_id):
    with executor.store.connection() as db:
        return load(db, plan_id)


def route_domain(executor, plan, actor):
    data = plan['data']
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE instances SET hostnames=?, updated=? WHERE id=?',
                   (json.dumps(data['hostnames']), now(), data['production_instance']))
    enqueue(executor, plan, 'domain', actor if '@' in str(actor) else 'system:promotion', plan['destination_server'],
            plan['destination_project'], 'route', {'hostnames': data['hostnames']}, 'Enabling HTTPS for the customer domain')


def approve(executor, actor, request):
    """Approval gates: go live, retire the demo. Typed confirmation is required for each."""
    with executor.store.connection() as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
    item = current(plan)
    if item is None or item['kind'] != 'approval' or item['status'] not in ('pending', 'failed'):
        raise ControlError('The plan is not waiting for an approval')
    target = f'{plan["destination_project"]}@{plan["destination_server"]}'
    phrase = {'go-live': f'GO LIVE {target}', 'retire-demo': f'RETIRE {plan["data"]["source_project"]}'}[item['key']]
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to approve')
    if item['key'] == 'go-live':
        manifest = lifecycle.template(executor, plan['data']['template'], plan['data']['version'])
        supplied = {name: lifecycle.text(request, f'supply.{name}', 2048) for name, entry in manifest['env'].items()
                    if entry.get('supply')}
        supplied = {name: value for name, value in supplied.items() if value}
        job = secrets.token_hex(16)
        sealed = lifecycle.seal_for(lifecycle.box_key(executor, plan['destination_server']), supplied, job, 'supplied')
        enqueue(executor, plan, 'go-live', actor, plan['destination_server'], plan['destination_project'], 'go-live',
                {'supplied': sealed}, 'Going live', job)
    else:
        enqueue(executor, plan, 'retire-demo', actor, plan['data']['source_server'], plan['data']['source_project'],
                'suspend', {}, 'Retiring the demo')
    with executor.store.connection(write=True) as db:
        lifecycle.audit(executor, db, actor, plan['destination_server'], plan['destination_project'], 'promotion',
                        'approved ' + item['key'], phrase)
    return plan['id']


def retry(executor, actor, request):
    with executor.store.connection(write=True) as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
        item = current(plan)
        if item is None or item['status'] != 'failed':
            raise ControlError('Only a failed stage can be retried')
        mark(plan, item['key'], 'pending', 'Retry requested')
        item.pop('job', None)
        save(db, plan)
        lifecycle.audit(executor, db, actor, plan['destination_server'], plan['destination_project'], 'promotion',
                        'retry ' + item['key'])
    return plan['id']


def finish(executor, plan):
    with executor.store.connection(write=True) as db:
        fresh = load(db, plan['id'])
        mark(fresh, 'operate', 'done', 'Monitoring active; daily encrypted backups scheduled; rollback window open for 14 days')
        fresh['status'] = 'completed'
        fresh['data']['rollback_until'] = now() + ROLLBACK_WINDOW
        db.execute("UPDATE instances SET status='active', updated=? WHERE id=?", (now(), fresh['data']['production_instance']))
        db.execute("UPDATE instances SET status='retired', updated=? WHERE id=?", (now(), fresh['data']['source_instance']))
        import backups
        backups.ensure_policy(db, plan['destination_server'], plan['destination_project'], backups.settings(executor))
        lifecycle.advance(db, executor, plan['customer'], 'live', 'system:promotion', 'Production is live')
        save(db, fresh)
        lifecycle.audit(executor, db, 'system:promotion', plan['destination_server'], plan['destination_project'], 'promotion',
                        'completed', 'Customer is live')


def rollback(executor, actor, request):
    """Pause production and bring the demo back. Data entered in production is kept, not deleted."""
    with executor.store.connection() as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
    if plan['status'] == 'rolled back' or (plan['status'] == 'completed' and now() > plan['data'].get('rollback_until', 0)):
        raise ControlError('The rollback window for this promotion has closed')
    phrase = f'ROLLBACK {plan["destination_project"]}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} to roll back')
    data = plan['data']
    busy = []  # Active jobs only: a domain stage waiting for DNS must not block a rollback.
    with executor.store.connection() as db:
        for server, project in ((plan['destination_server'], plan['destination_project']),
                                (data['source_server'], data['source_project'])):
            if db.execute("SELECT 1 FROM jobs WHERE server=? AND project=? AND status IN ('queued','running','dispatched','needs review')",
                          (server, project)).fetchone():
                busy.append(project)
    if busy:
        # Rolling back under a running stage would let it finish afterwards, for example a go-live.
        raise ControlError('Wait for the running work to finish before rolling back: ' + ', '.join(busy))
    jobs = []
    if data.get('production_instance'):
        production = lifecycle.instance_row(executor, data['production_instance'])
        if production['status'] in ('active', 'staged'):
            jobs.append(executor.store.enqueue(actor, plan['destination_server'], plan['destination_project'], 'suspend', {},
                                               'Rollback: pausing production'))
    demo = lifecycle.instance_row(executor, data['source_instance'])
    if demo['status'] in ('retired', 'suspended'):
        jobs.append(executor.store.enqueue(actor, data['source_server'], data['source_project'], 'resume', {},
                                           'Rollback: resuming the demo'))
    if None in jobs:
        raise ControlError('Rollback could not be queued; nothing was changed. Try again in a moment.')
    with executor.store.connection(write=True) as db:
        fresh = load(db, plan['id'])
        fresh['status'] = 'rolled back'
        db.execute("UPDATE instances SET status='active', updated=? WHERE id=? AND status='retired'", (now(), data['source_instance']))
        lifecycle.advance(db, executor, plan['customer'], 'won', actor, 'Promotion rolled back')
        save(db, fresh)
        lifecycle.audit(executor, db, actor, plan['destination_server'], plan['destination_project'], 'promotion',
                        'rolled back', 'Revert any DNS records changed for the customer domain')
    return {'plan': plan['id'], 'jobs': [job for job in jobs if job]}


def promotions_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [load(db, row['id']) for row in db.execute('SELECT id FROM promotions ORDER BY updated DESC LIMIT 50')]
    for plan in rows:
        plan['data'].pop('transfer', None)
        if not operator:
            plan.pop('actor', None)
    return {'promotions': rows}


def promotion_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        plan = load(db, lifecycle.text(request, 'plan', 16))
    manifest = lifecycle.template(executor, plan['data']['template'], plan['data']['version'])
    server = next((row for row in executor.fleet.servers() if row['host'] == plan['destination_server']), {})
    plan['manifest'] = {'title': manifest['title'], 'roles': manifest['public']['roles'], 'primary': manifest['public']['primary'],
                        'supplied': [{'name': name, 'label': entry['label'], 'secret': bool(entry.get('secret'))}
                                     for name, entry in manifest['env'].items() if entry.get('supply')]}
    plan['destination'] = {key: server.get(key) for key in ('label', 'address', 'hostname', 'presence', 'provider', 'location')}
    plan['customer_record'] = lifecycle.customer(executor, plan['customer'])
    plan['current'] = (current(plan) or {}).get('key')
    plan['data'].pop('transfer', None)
    return plan


def install(executor, state_dir):
    import relay
    executor.relay = relay.Relay(executor.store, state_dir / 'relay')
    executor.fleet.completions['blob-put'] = executor.relay.put
    executor.fleet.completions['blob-get'] = executor.relay.get
    executor.fleet.observers.append(observe)
    executor.pumps.append(pump)
    executor.ticks.append(executor.relay.sweep)
    executor.views.update({'promotions': promotions_view, 'promotion': promotion_view})
    executor.operator_routes.update({'promotion-start': start, 'promotion-select': select, 'promotion-domain': domain,
                                     'promotion-approve': approve, 'promotion-retry': retry, 'promotion-rollback': rollback})
