"""Install Phase 3 feature modules into the controller.

Each module contributes viewer routes (read-only data for the dashboard),
operator routes (registry edits, audited) and job actions (reviewed, typed
confirmation, executed by an agent or by the controller itself).
"""
import json
import re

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
            'series': series, 'forecasts': forecasts, 'isolation': findings, 'jobs': jobs,
            'range': next((key for key, value in RANGES.items() if value == seconds), '24h')}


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
    return check


def remote_logs(executor, actor, request):
    """Logs are read-only, so they skip typed confirmation but stay operator-only and audited."""
    server, project = text(request, 'server', 63), text(request, 'project', 63)
    executor.permitted(project, 'logs', server)
    job = executor.store.enqueue(actor, server, project, 'logs', {}, 'Requested recent log lines')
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


def install(executor, state_dir):
    executor.views.update(fleet=fleet_view, server=server_view, job=job_view, audit=audit_view, backups=backups_view)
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
    import arcarchive_intake
    # backups last among the Phase 3-4 modules: it wraps other modules' job builds.
    return [resources, lifecycle, promotion, onboarding, backups, infrastructure, applications, arcarchive_intake]


SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
