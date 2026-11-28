"""Deterministic synthetic fleet data for tests, rehearsals and screenshots.

Every value is synthetic. Addresses use documentation ranges (RFC 5737), and
no hostnames, images or volumes refer to real customer data.
"""
import datetime as dt
import hashlib
import math
import random

GiB = 1024 ** 3
MiB = 1024 ** 2

SERVERS = {
    'vlyntro-core-01': {
        'label': 'Vlyntro Core 01', 'environment': 'production', 'hostname': 'vlyntro-core-01',
        'address': '192.0.2.41', 'provider': 'SSD Nodes', 'location': 'Seattle',
        'purpose': 'Consolidated production host for Vlyntro, ArcSales and client workloads',
        'cpus': 4, 'memory': 16 * GiB, 'disk': 320 * 10 ** 9, 'os': 'Ubuntu 26.04 LTS',
    },
    'vlyntro-dev': {
        'label': 'Vlyntro Dev', 'environment': 'production', 'hostname': 'vlyntro-dev',
        'address': '198.51.100.17', 'provider': 'Legacy VPS', 'location': '',
        'purpose': 'Legacy CRM and Summit host. Migration source.',
        'cpus': 1, 'memory': int(1.6 * GiB), 'disk': 40 * 10 ** 9, 'os': 'Ubuntu 26.04.1 LTS',
    },
    'arcsales-01': {
        'label': 'ArcSales', 'environment': 'production', 'hostname': 'arcsales-01',
        'address': '203.0.113.60', 'provider': 'Legacy VPS', 'location': '',
        'purpose': 'ArcSales application, workers and database. Migration source.',
        'cpus': 2, 'memory': 4 * GiB, 'disk': 80 * 10 ** 9, 'os': 'Ubuntu 24.04 LTS',
    },
    'northwind-vps': {
        'label': 'Northwind production', 'environment': 'production', 'hostname': 'northwind-vps',
        'address': '192.0.2.88', 'provider': 'SSD Nodes', 'location': 'Seattle',
        'purpose': 'Dedicated CRM for Northwind Glass',
        'cpus': 2, 'memory': 4 * GiB, 'disk': 80 * 10 ** 9, 'os': 'Ubuntu 26.04 LTS',
    },
}

# (project, service, image, memory MiB, cpu %, database engine, singleton)
WORKLOADS = {
    'vlyntro-core-01': [
        ('caddy', 'caddy', 'caddy:2.11', 38, 0.4, '', False),
        ('vlyntro-deploy', 'dashboard', 'ghcr.io/kingnazz/vlyntro-deploy@sha256:' + 'd1' * 32, 46, 0.3, '', False),
        ('vlyntro-deploy', 'controller', 'ghcr.io/kingnazz/vlyntro-deploy@sha256:' + 'd1' * 32, 71, 0.8, '', False),
        ('vlyntro-deploy', 'gateway', 'ghcr.io/kingnazz/vlyntro-deploy@sha256:' + 'd1' * 32, 29, 0.1, '', False),
        ('vlyntro-deploy', 'tunnel', 'cloudflare/cloudflared:2026.11.2', 24, 0.2, '', False),
        ('client-northwind', 'app', 'ghcr.io/kingnazz/northwind-portal@sha256:' + 'a3' * 32, 212, 2.1, '', False),
        ('client-northwind', 'db', 'postgres:17-alpine', 96, 0.6, 'postgres', False),
        ('demo-harbor', 'app', 'ghcr.io/kingnazz/harbor-demo@sha256:' + 'b7' * 32, 118, 0.7, '', False),
    ],
    'vlyntro-dev': [
        ('caddy', 'caddy', 'caddy:2.11.8', 41, 0.5, '', False),
        ('vlyntro-crm', 'app', 'ghcr.io/kingnazz/vlyntro-crm@sha256:' + 'c4' * 32, 266, 4.2, '', False),
        ('vlyntro-crm', 'db', 'postgres:17', 124, 1.1, 'postgres', False),
        ('vlyntro-crm', 'rfp-collector', 'ghcr.io/kingnazz/vlyntro-crm@sha256:' + 'c4' * 32, 93, 0.9, '', True),
        ('vlyntro-crm', 'backup', 'ghcr.io/kingnazz/vlyntro-crm-backup@sha256:' + 'e5' * 32, 12, 0.0, '', True),
        ('summitcrm', 'app', 'summitcrm-app:local', 142, 1.4, '', False),
        ('summitcrm', 'db', 'postgres:17', 88, 0.5, 'postgres', False),
    ],
    'northwind-vps': [
        ('vlyntro-caddy', 'caddy', 'caddy:2.10-alpine', 31, 0.2, '', False),
        ('crm-northwind-glass', 'web', 'ghcr.io/kingnazz/reference-crm@sha256:' + '9e' * 32, 118, 1.2, '', False),
        ('crm-northwind-glass', 'db', 'postgres:17-alpine', 74, 0.4, 'postgres', False),
    ],
    'arcsales-01': [
        ('caddy', 'caddy', 'caddy:2.11', 36, 0.3, '', False),
        ('arcsales', 'web', 'ghcr.io/kingnazz/arcsales@sha256:' + 'f6' * 32, 412, 6.5, '', False),
        ('arcsales', 'worker', 'ghcr.io/kingnazz/arcsales@sha256:' + 'f6' * 32, 388, 9.1, '', True),
        ('arcsales', 'scheduler', 'ghcr.io/kingnazz/arcsales@sha256:' + 'f6' * 32, 134, 0.8, '', True),
        ('arcsales', 'outreach-mailer', 'ghcr.io/kingnazz/arcsales@sha256:' + 'f6' * 32, 162, 1.9, '', True),
        ('arcsales', 'db', 'postgres:17', 612, 4.8, 'postgres', False),
        ('arcsales', 'redis', 'redis:7.4-alpine', 58, 0.6, 'redis', False),
    ],
}

LIMITS = {
    ('vlyntro-deploy', 'dashboard'): (128, 0.25, 48), ('vlyntro-deploy', 'controller'): (192, 0.5, 64),
    ('vlyntro-deploy', 'gateway'): (96, 0.25, 48), ('vlyntro-deploy', 'tunnel'): (96, 0.25, 48),
    ('client-northwind', 'app'): (512, 1.0, 256), ('client-northwind', 'db'): (384, 1.0, 128),
    ('demo-harbor', 'app'): (256, 0.5, 128), ('caddy', 'caddy'): (128, 0.5, 128),
}

DOMAINS = {
    'vlyntro-core-01': [('deploy.vlyntro.com', 'Cloudflare tunnel'), ('northwind.example.com', 'client-northwind-app-1:3000'),
                        ('harbor-demo.example.com', 'demo-harbor-app-1:8080')],
    'vlyntro-dev': [('crm.vlyntro.com', 'vlyntro-crm-app-1:3000'), ('proposals.vlyntro.com', 'vlyntro-crm-app-1:3000'),
                    ('invoice.vlyntro.com', 'vlyntro-crm-app-1:3000'), ('summit-dev.vlyntro.com', 'summitcrm-app:3000'),
                    ('dev.vlyntro.com', 'Caddy response')],
    'arcsales-01': [('app.arcsales.example', 'arcsales-web-1:8000'), ('api.arcsales.example', 'arcsales-web-1:8000')],
    'northwind-vps': [('crm.northwind.example', 'crm-northwind-glass-web:8000')],
}


def wave(at, seed, base, amplitude=0.25, noise=0.08):
    """Daily cycle with deterministic noise: busier during Pacific business hours."""
    rng = random.Random(f'{seed}:{at // 300}')
    hour = (at / 3600 - 8) % 24
    cycle = math.sin((hour - 9) / 24 * 2 * math.pi)
    return max(0.0, base * (1 + amplitude * cycle + rng.uniform(-noise, noise)))


def container(server, project, service, image, memory, cpu, engine, singleton, at, index):
    limit = LIMITS.get((project, service))
    name = f'{project}-{service}-1' if project != 'caddy' else 'vlyntro-caddy'
    networks = [f'{project}_default']
    if service in ('app', 'web', 'caddy', 'dashboard', 'gateway', 'tunnel'):
        networks.append('vlyntro-proxy')
    mounts = []
    if engine == 'postgres':
        mounts.append({'type': 'volume', 'name': f'{project}_db', 'destination': '/var/lib/postgresql/data',
                       'writable': True, 'docker_socket': False})
    if service in ('app', 'web') and project != 'demo-harbor':
        mounts.append({'type': 'volume', 'name': f'{project}_uploads', 'destination': '/app/uploads',
                       'writable': True, 'docker_socket': False})
    ports = {'80/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '80'}], '443/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '443'}]} \
        if project == 'caddy' else {}
    used = int(wave(at, f'{server}{name}m', memory, 0.12, 0.04) * MiB)
    restarts = 3 if (server, service) == ('arcsales-01', 'worker') else 0
    created = dt.datetime.fromtimestamp(at - 86400 * (3 + index), dt.timezone.utc).isoformat()
    return {
        'name': name, 'image': image, 'image_id': 'sha256:' + hashlib.sha256(f'{server}/{name}'.encode()).hexdigest(),
        'created': created, 'state': 'running', 'health': 'healthy' if service in ('app', 'web', 'db', 'dashboard') else 'not configured',
        'project': project, 'service': service, 'oneoff': False, 'revision': '', 'ports': ports, 'mounts': mounts,
        'networks': sorted(networks), 'database': engine, 'databases': [project.replace('-', '_')] if engine == 'postgres' else [],
        'restart_count': restarts, 'oom_killed': False, 'exit_code': 0, 'started_at': created,
        'restart_policy': 'unless-stopped',
        'memory_limit': limit[0] * MiB if limit else None, 'memory_reservation': None,
        'cpu_limit': limit[1] if limit else None, 'cpu_shares': None, 'pids_limit': limit[2] if limit else None,
        'cpu_percent': round(wave(at, f'{server}{name}c', cpu, 0.6, 0.3), 2), 'memory_bytes': used,
        'pids': 4 + index * 3,
        'isolation': {'network_mode': networks[0], 'privileged': False, 'cap_add': ['NET_BIND_SERVICE'] if project == 'caddy' else [],
                      'pid_mode': '', 'ipc_mode': 'private', 'readonly_rootfs': project == 'vlyntro-deploy',
                      'no_new_privileges': project in ('vlyntro-deploy', 'client-northwind', 'caddy'),
                      'root_user': project not in ('vlyntro-deploy',)},
        'singleton': singleton,
    }


def snapshot(server, at):
    spec = SERVERS[server]
    containers = [container(server, *row, at, index) for index, row in enumerate(WORKLOADS[server])]
    for row in containers:
        row.pop('singleton')
    used = sum(row['memory_bytes'] for row in containers) + int(spec['memory'] * 0.11)
    cpu = min(97.0, sum(row['cpu_percent'] for row in containers) / spec['cpus'] + wave(at, server + 'cpu', 3, 0.5, 0.3))
    disk_growth = (at % (86400 * 30)) / 86400 * 0.12 * GiB
    disk_used = int(spec['disk'] * (0.31 if server == 'vlyntro-core-01' else 0.55) + disk_growth)
    collected = dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
    swap = int(512 * MiB) if server == 'vlyntro-dev' else 0
    volumes = sorted({mount['name'] for row in containers for mount in row['mounts']})
    return {
        'schema': 1, 'host': spec['hostname'], 'collected_at': collected, 'errors': [],
        'resources': {'cpu_percent': round(cpu, 1), 'cpu_count': spec['cpus'], 'load': [round(cpu / 100 * spec['cpus'], 2)] * 3,
                      'memory_total': spec['memory'], 'memory_used': min(used, spec['memory'] - 64 * MiB),
                      'swap_total': GiB, 'swap_used': swap, 'uptime_seconds': 21 * 86400 + at % 86400},
        'disks': [{'path': '/', 'type': 'ext4', 'used': disk_used, 'total': spec['disk']}],
        'network': {'rx_bytes': int(at * 41_000) % 2 ** 62, 'tx_bytes': int(at * 23_000) % 2 ** 62},
        'system': {'os': spec['os'], 'kernel': '6.14.0-vlyntro', 'architecture': 'x86_64', 'docker': '29.9.3', 'compose': '5.7.1'},
        'listeners': [{'protocol': 'tcp', 'address': '0.0.0.0:22'}, {'protocol': 'tcp', 'address': '0.0.0.0:443'}],
        'services': [{'name': 'docker.service', 'description': 'Docker Application Container Engine'},
                     {'name': 'vlyntro-agent.service', 'description': 'Vlyntro Deploy agent'}],
        'repositories': [],
        'containers': containers,
        'projects': [{'name': name, 'status': 'running', 'files': [f'/srv/vlyntro/projects/{name}/compose.yaml']}
                     for name in sorted({row['project'] for row in containers})],
        'volumes': [{'name': name, 'driver': 'local', 'scope': 'local', 'project': name.split('_')[0],
                     'size': int((2.4 if name.endswith('_db') else 0.7) * GiB if 'arcsales' in name else 180 * MiB)}
                    for name in volumes],
        'domains': [{'name': name, 'upstream': upstream} for name, upstream in DOMAINS[server]],
        'probes': [{'name': name, 'url': f'https://{name}/', 'status': 'healthy', 'code': 200,
                    'latency_ms': 40 + index * 9, 'scope': 'Public HTTPS'} for index, (name, _) in enumerate(DOMAINS[server])],
        'deployments': [],
    }


def policy_summary(server):
    summary = {}
    for project, service, _, _, _, engine, singleton in WORKLOADS[server]:
        rule = summary.setdefault(project, {'environment': 'protected' if project == 'caddy' else 'production',
                                            'actions': [], 'services': [], 'logs': False, 'budget': '', 'singletons': []})
        rule['services'].append(service)
        if singleton:
            rule['singletons'].append(service)
    budgets = {'arcsales': 'ArcSales', 'vlyntro-crm': 'Vlyntro CRM', 'summitcrm': 'Client deployments',
               'client-northwind': 'Client deployments', 'demo-harbor': 'Client deployments',
               'vlyntro-deploy': 'Vlyntro Deploy', 'caddy': 'Shared infrastructure'}
    for project, rule in summary.items():
        rule['budget'] = budgets.get(project, '')
        if project == 'vlyntro-deploy':
            rule['actions'] = ['backup-offsite', 'resources', 'logs', 'restore-test']
        elif project.startswith(('client-', 'demo-')):
            rule['environment'] = 'development' if project.startswith('demo-') else 'production'
            rule['actions'] = ['start', 'stop', 'restart', 'backup-offsite', 'restore-test', 'resources', 'release',
                               'logs', 'suspend', 'resume', 'archive', 'restore', 'migrate-inspect', 'migrate-export',
                               'migrate-import', 'migrate-activate']
            rule['logs'] = True
        elif project != 'caddy':
            rule['actions'] = ['backup-offsite', 'restore-test', 'resources', 'migrate-inspect', 'migrate-export',
                               'migrate-activate']
    return summary
