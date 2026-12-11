"""Install Phase 3 feature modules into the controller.

Each module contributes viewer routes (read-only data for the dashboard),
operator routes (registry edits, audited) and job actions (reviewed, typed
confirmation, executed by an agent or by the controller itself).
"""
import json
import re
import time

import isolation
from control import ControlError
from fleet import presence

RANGES = {'1h': 3600, '24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400}
REMOTE_COMPOSE = ('start', 'stop', 'restart', 'redeploy', 'backup', 'archive', 'restore')


def text(request, key, limit=200):
    value = request.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ''


def server_row(executor, host):
    for row in executor.fleet.servers():
        if row['host'] == host:
            return row
    raise ControlError('Server not found')


def host_summary(snapshot):
    if not snapshot:
        return {}
    resources = snapshot.get('resources', {})
    root = next((disk for disk in snapshot.get('disks', []) if disk.get('path') == '/'), {})
    containers = [row for row in snapshot.get('containers', []) if not row.get('oneoff')]
    return {
        'cpu_percent': resources.get('cpu_percent'), 'cpu_count': resources.get('cpu_count'),
        'memory_used': resources.get('memory_used'), 'memory_total': resources.get('memory_total'),
        'swap_used': resources.get('swap_used'), 'swap_total': resources.get('swap_total'),
        'disk_used': root.get('used'), 'disk_total': root.get('total'),
        'uptime_seconds': resources.get('uptime_seconds'), 'load': resources.get('load', []),
        'containers': len(containers), 'running': sum(row.get('state') == 'running' for row in containers),
        'unhealthy': sum(row.get('health') == 'unhealthy' for row in containers),
        'oom': sum(bool(row.get('oom_killed')) for row in containers),
        'projects': len({row.get('project') for row in containers if row.get('project')}),
        'system': snapshot.get('system', {}), 'collected_at': snapshot.get('collected_at'),
        'probes': [{key: probe.get(key) for key in ('name', 'status', 'code', 'latency_ms')}
                   for probe in snapshot.get('probes', [])],
        'errors': snapshot.get('errors', []),
    }


def fleet_view(executor, actor, operator, request):
    metrics = executor.fleet.metrics
    servers = []
    for row in executor.fleet.servers():
        snapshot, policy, at = executor.fleet.snapshot(row['host'])
        servers.append({**row, 'summary': host_summary(snapshot), 'projects': sorted(policy),
                        'cpu': metrics.query(row['host'], 'host', 'cpu', 86400, 48),
                        'mem': metrics.query(row['host'], 'host', 'mem_used', 86400, 48)})
    return {'servers': servers, 'controller': {'fingerprint': executor.fleet.fingerprint}}


def server_view(executor, actor, operator, request):
    host = text(request, 'server', 63)
    row = server_row(executor, host)
    seconds = RANGES.get(text(request, 'range', 4), 86400)
    snapshot, policy, at = executor.fleet.snapshot(host)
    metrics = executor.fleet.metrics
    series = {name: metrics.query(host, 'host', name, seconds, 96)
              for name in ('cpu', 'mem_used', 'disk_used', 'net_rx', 'net_tx', 'load1', 'swap_used')}
    summary = host_summary(snapshot)
    forecasts = {
        'disk': metrics.forecast(host, 'host', 'disk_used', summary.get('disk_total'), 30),
        'memory': metrics.forecast(host, 'host', 'mem_used', summary.get('memory_total'), 30),
    }
    shared = ('vlyntro-proxy',)
    findings = isolation.audit(snapshot.get('containers', []), shared) if snapshot else {}
    with executor.store.connection() as db:
        jobs = [dict(job) for job in db.execute(
            "SELECT id, project, action, status, updated, detail FROM jobs WHERE server=? AND status!='draft' "
            'ORDER BY updated DESC LIMIT 15', (host,))]
    if not operator:
        snapshot = dict(snapshot or {})
        snapshot.pop('services', None)
    return {'server': row, 'snapshot': snapshot, 'policy': policy, 'telemetry_at': at, 'summary': summary,
            'uptime': uptime(metrics, host, 'host', 'cpu'),
            'series': series, 'forecasts': forecasts, 'isolation': findings, 'jobs': jobs,
            'range': next((key for key, value in RANGES.items() if value == seconds), '24h')}


USAGE_RANGES = ('24h', '7d', '30d')


def uptime(metrics, server, scope, metric, now=None):
    """Thirty days of reporting coverage and the overall share, from samples already stored."""
    days = metrics.coverage(server, scope, metric, 30, now)
    known = [fraction for _, fraction in days if fraction is not None]
    return {'days': [{'at': at, 'fraction': fraction} for at, fraction in days],
            'percent': round(sum(known) / len(known) * 100, 2) if known else None}


def usage_range(request):
    chosen = text(request, 'range', 4)
    return chosen if chosen in USAGE_RANGES else '24h'


def combine(groups, mode):
    """Merge [(bucket, avg, peak)] lists from several servers: 'sum' adds them, 'mean' averages the servers reporting."""
    merged = {}
    for rows in groups:
        for at, avg, peak in rows:
            entry = merged.setdefault(at, [0.0, 0.0, 0])
            entry[0] += avg
            entry[1] += peak
            entry[2] += 1
    if mode == 'mean':
        return [(at, avg / count, peak / count) for at, (avg, peak, count) in sorted(merged.items())]
    return [(at, avg, peak) for at, (avg, peak, count) in sorted(merged.items())]


def usage_view(executor, actor, operator, request):
    """Fleet-wide resource use over 24 hours, 7 or 30 days, the busiest servers, 30-day uptime and success rates."""
    chosen = usage_range(request)
    seconds, now = RANGES[chosen], int(time.time())
    metrics = executor.fleet.metrics
    reporting = [row for row in executor.fleet.servers() if row['status'] == 'enrolled']
    per = {row['host']: {name: metrics.query(row['host'], 'host', name, seconds, 96, now)
                         for name in ('cpu', 'mem_used', 'disk_used', 'net_rx', 'net_tx')} for row in reporting}
    capacity = {'memory_total': 0, 'disk_total': 0}
    for row in reporting:
        summary = host_summary(executor.fleet.snapshot(row['host'])[0])
        for key in capacity:
            capacity[key] += summary.get(key) or 0
    series = {'cpu': combine([per[host]['cpu'] for host in per], 'mean')}
    for name in ('mem_used', 'disk_used', 'net_rx', 'net_tx'):
        series[name] = combine([per[host][name] for host in per], 'sum')

    def mean(rows, index=1):
        return sum(row[index] for row in rows) / len(rows) if rows else None
    busiest = sorted(({'host': row['host'], 'label': row['label'], 'cpu': mean(per[row['host']]['cpu']),
                       'cpu_peak': max((peak for _, _, peak in per[row['host']]['cpu']), default=None),
                       'mem': mean(per[row['host']]['mem_used']), 'net_rx': mean(per[row['host']]['net_rx']),
                       'net_tx': mean(per[row['host']]['net_tx'])} for row in reporting),
                     key=lambda item: -(item['cpu'] or 0))
    since = now - 30 * 86400
    with executor.store.connection() as db:
        deploys = dict(db.execute("SELECT status, count(*) FROM deployments WHERE created >= ? AND status IN ('succeeded','failed') "
                                  'GROUP BY status', (since,)).fetchall())
        saved = dict(db.execute("SELECT status, count(*) FROM jobs WHERE action='backup-offsite' AND updated >= ? "
                                "AND status IN ('succeeded','failed') GROUP BY status", (since,)).fetchall())
    return {'range': chosen, 'servers': len(reporting), 'series': series, 'capacity': capacity, 'busiest': busiest[:5],
            'uptime': [{'host': row['host'], 'label': row['label'], **uptime(metrics, row['host'], 'host', 'cpu', now)}
                       for row in reporting],
            'rates': {'deploys': {'succeeded': deploys.get('succeeded', 0), 'failed': deploys.get('failed', 0)},
                      'backups': {'succeeded': saved.get('succeeded', 0), 'failed': saved.get('failed', 0)}}}


def app_usage_view(executor, actor, operator, request):
    """One application's CPU and memory (all its containers together) and 30 days of running coverage."""
    import lifecycle
    row = lifecycle.instance_row(executor, text(request, 'instance', 16))
    chosen = usage_range(request)
    metrics, scope = executor.fleet.metrics, 'p:' + row['project']
    series = {name: metrics.query(row['server'], scope, name, RANGES[chosen], 96) for name in ('cpu', 'mem')}
    return {'range': chosen, 'series': series, 'uptime': uptime(metrics, row['server'], scope, 'cpu')}


def issue_code(executor, actor, request):
    return executor.fleet.issue_code(actor, text(request, 'server', 63))


def revoke_server(executor, row):
    executor.fleet.revoke(row['actor'], row['project'])
    return {'detail': 'Agent key revoked'}


def remove_server(executor, row):
    executor.fleet.remove(row['actor'], row['project'])
    return {'detail': 'Server removed from the registry'}


def registry_check(kind):
    def check(executor, server, project):
        if server != 'controller':
            raise ControlError('Registry changes run on the controller')
        row = server_row(executor, project)
        if kind == 'revoke' and row['status'] == 'revoked':
            raise ControlError('Server is already revoked')
        if kind == 'remove' and row['status'] == 'enrolled':
            raise ControlError('Revoke the server before removing it')
        if kind == 'remove':
            with executor.store.connection() as db:
                left = [item['project'] for item in db.execute(
                    "SELECT project FROM instances WHERE server=? AND status NOT IN ('deleted', 'retired', 'replaced')", (project,))]
            if left:
                raise ControlError('Delete or move its applications first: ' + ', '.join(left[:5]))
    return check


def remote_logs(executor, actor, request):
    """Logs are read-only, so they skip typed confirmation but stay operator-only and audited."""
    server, project = text(request, 'server', 63), text(request, 'project', 63)
    executor.permitted(project, 'logs', server)
    service = text(request, 'service', 63)
    if service and (server == 'local' or service not in (executor.fleet.policy(server).get(project) or {}).get('services', [])):
        raise ControlError('This service is not part of the project')  # The agent checks its own rule again.
    job = executor.store.enqueue(actor, server, project, 'logs', {'service': service} if service else {},
                                 f'Requested recent log lines{" of " + service if service else ""}')
    if job is None:
        raise ControlError('Another job is active for this project')
    return job


def job_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        row = db.execute('SELECT * FROM jobs WHERE id=?', (text(request, 'id', 32),)).fetchone()
    if row is None:
        raise ControlError('Job not found')
    job = dict(row)
    job['result'] = json.loads(job['result'] or '{}')
    job['args'] = json.loads(job['args'] or '{}')
    if not operator:
        job.pop('actor', None)
        job['result'].pop('logs', None)
    return job


def audit_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        entries = [dict(row) for row in db.execute(
            'SELECT seq, at, actor, server, project, action, event, detail FROM journal ORDER BY seq DESC LIMIT 200')]
    if not operator:
        for row in entries:
            row['actor'] = ''
    return {'entries': entries, 'chain': executor.store.verify_journal()}


def backups_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        policies = [dict(row) for row in db.execute('SELECT * FROM backup_policies ORDER BY server, project')]
        backups = [dict(row) for row in db.execute('SELECT id, server, project, created, status, bytes, verify_status FROM backups '
                                                    'ORDER BY created DESC LIMIT 50')]
    return {'policies': policies, 'backups': backups, 'store': 'not configured'}


ROLLUP_EVERY = 300


def rollup_tick(executor):
    """Summarise metric samples into 15-minute and 6-hour rollups and prune raw samples past 48 hours.

    Ranges longer than 48 hours read only the rollups, so without this the 7 and 30 day charts stay empty and
    raw samples are kept forever. The first run summarises all retained history; later runs take a fraction of a second.
    """
    now = time.monotonic()
    if now - getattr(executor, 'rolled_up', -ROLLUP_EVERY) < ROLLUP_EVERY:
        return
    executor.rolled_up = now
    executor.fleet.metrics.rollup()


def install(executor, state_dir):
    executor.views.update(fleet=fleet_view, server=server_view, job=job_view, audit=audit_view, backups=backups_view,
                          usage=usage_view, **{'app-usage': app_usage_view})
    executor.ticks.append(rollup_tick)
    executor.operator_routes.update({'enroll-code': issue_code, 'remote-logs': remote_logs,
                                     'server-update': lambda executor, actor, request: executor.fleet.update(actor, request)})
    for action in REMOTE_COMPOSE:
        executor.job_actions.setdefault(action, {'timeout': 900 if action != 'backup' else 1800})
    executor.job_actions['logs'] = {'timeout': 120}
    executor.job_actions['revoke'] = {'controller': revoke_server, 'check': registry_check('revoke')}
    executor.job_actions['remove-server'] = {'controller': remove_server, 'check': registry_check('remove')}
    original = executor.remote_actions

    def remote_actions(server, project):
        if server == 'controller':
            return ['revoke', 'remove-server']
        return original(server, project)
    executor.remote_actions = remote_actions
    for module in _modules():
        module.install(executor, state_dir)


def _modules():
    """Feature modules installed after the fleet core."""
    import lifecycle
    import onboarding
    import promotion
    import backups
    import resources
    import infrastructure
    import applications
    import github_app
    import releases
    # backups last among the Phase 3-4 modules: it wraps other modules' job builds.
    return [resources, lifecycle, promotion, onboarding, backups, infrastructure, applications, github_app, releases]


SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
