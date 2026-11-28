"""Per-project isolation audit computed from container telemetry.

Docker isolation is a shared-kernel boundary. These checks catch configuration
that weakens it further (privileged containers, host namespaces, Docker socket
mounts, cross-project networks and volumes, public database ports). They do
not make co-hosted untrusted workloads safe; see docs/phase-3/security-review.md.
"""
SEVERITY = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}
DANGEROUS_CAPS = {'SYS_ADMIN', 'NET_ADMIN', 'SYS_PTRACE', 'SYS_MODULE', 'DAC_READ_SEARCH', 'NET_RAW', 'ALL',
                  'SYS_RAWIO', 'BPF', 'PERFMON'}
PUBLIC_HOSTS = {'', '0.0.0.0', '::'}


def published(row):
    for internal, bindings in (row.get('ports') or {}).items():
        for binding in bindings or ():
            yield internal, str(binding.get('HostIp', '')), str(binding.get('HostPort', ''))


def audit(containers, shared_networks=('vlyntro-proxy',), proxy_projects=('caddy',)):
    """Return {project: [finding, ...]} with findings sorted by severity."""
    by_project, network_owners, volume_owners = {}, {}, {}
    for row in containers:
        project = row.get('project') or row.get('name', '')
        by_project.setdefault(project, []).append(row)
        for network in row.get('networks', []):
            network_owners.setdefault(network, set()).add(project)
        for mount in row.get('mounts', []):
            if mount.get('type') == 'volume' and mount.get('name'):
                volume_owners.setdefault(mount['name'], set()).add(project)
    results = {}
    for project, rows in by_project.items():
        findings = []

        def add(severity, check, message, container=''):
            findings.append({'severity': severity, 'check': check, 'message': message, 'container': container})

        for row in rows:
            if row.get('oneoff'):
                continue
            name, iso = row.get('name', ''), row.get('isolation') or {}
            if iso.get('privileged'):
                add('critical', 'privileged', 'Runs privileged with full host device access', name)
            if any(mount.get('docker_socket') for mount in row.get('mounts', [])):
                add('critical', 'docker-socket', 'Mounts the Docker socket, which grants host root', name)
            if iso.get('network_mode') == 'host':
                add('high', 'host-network', 'Shares the host network namespace', name)
            if iso.get('pid_mode') == 'host' or iso.get('ipc_mode') == 'host':
                add('high', 'host-namespace', 'Shares host PID or IPC namespace', name)
            caps = {str(cap).removeprefix('CAP_') for cap in iso.get('cap_add', [])}
            if caps & DANGEROUS_CAPS:
                add('high', 'capabilities', 'Adds ' + ', '.join(sorted(caps & DANGEROUS_CAPS)), name)
            for internal, host, port in published(row):
                if row.get('database') and host not in ('127.0.0.1', '::1'):
                    add('critical', 'public-database', f'Database port {internal} is published on {host or "all interfaces"}:{port}', name)
                elif row.get('database'):
                    add('medium', 'database-port', f'Database port {internal} is published on loopback', name)
                elif host in PUBLIC_HOSTS and project not in proxy_projects:
                    add('medium', 'public-port', f'{internal} is published on all interfaces. Route it through Caddy.', name)
            if row.get('state') == 'running':
                if not row.get('memory_limit'):
                    add('medium', 'memory-limit', 'No memory limit; one leak can exhaust the host', name)
                if not row.get('pids_limit'):
                    add('low', 'pids-limit', 'No process limit', name)
                if row.get('health') == 'not configured' and not row.get('database'):
                    add('low', 'healthcheck', 'No health check', name)
            if not iso.get('no_new_privileges', True):
                add('low', 'no-new-privileges', 'no-new-privileges is not set', name)
        for network in sorted({network for row in rows for network in row.get('networks', [])}):
            others = network_owners.get(network, set()) - {project}
            if others and network not in shared_networks:
                add('high', 'shared-network', f'Network {network} is shared with {", ".join(sorted(others))}')
        for volume in sorted({mount['name'] for row in rows for mount in row.get('mounts', [])
                              if mount.get('type') == 'volume' and mount.get('name')}):
            others = volume_owners.get(volume, set()) - {project}
            if others:
                add('high', 'shared-volume', f'Volume {volume} is also mounted by {", ".join(sorted(others))}')
        findings.sort(key=lambda item: (SEVERITY[item['severity']], item['check'], item['container']))
        results[project] = findings
    return results


def grade(findings):
    worst = min((SEVERITY[item['severity']] for item in findings), default=4)
    return {0: 'exposed', 1: 'weak', 2: 'review', 3: 'good', 4: 'strong'}[worst]
