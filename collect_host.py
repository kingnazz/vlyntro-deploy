"""Create a sanitized inventory snapshot on the Linux host."""
import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_SNAPSHOT = 2 * 1024 * 1024
UNITS = {'B': 1, 'kB': 1000, 'KB': 1000, 'MB': 1000 ** 2, 'GB': 1000 ** 3, 'TB': 1000 ** 4,
         'KiB': 1024, 'MiB': 1024 ** 2, 'GiB': 1024 ** 3, 'TiB': 1024 ** 4}
VIRTUAL_INTERFACES = re.compile(r'^(?:lo|docker\d*|br-[0-9a-f]+|veth[0-9a-f]+|virbr\d+|cni\d+|flannel\..*|cali.*|tun\d+)$')
REPOSITORY = re.compile(
    r'(?:https://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github(?:\.com)?(?:-[\w-]+)?:)'
    r'([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)'
)
DATABASE = re.compile(r'^(postgres(?:ql)?|postgis|mysql|mariadb|mongo(?:db)?|redis|valkey|libsql|pgvector|timescaledb)(?:[-_:]|$)', re.I)


def command(*args, timeout=8, allow_partial=False):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode and not (allow_partial and result.stdout):
        raise RuntimeError(f'{args[0]} inspection failed')
    return result.stdout


def number(value, kind=int):
    return value if type(value) is kind else None


def path(document, *keys):
    for key in keys:
        if not isinstance(document, dict):
            return None
        document = document.get(key)
    return document


def project_container(raw):
    """Copy an allowlisted subset of `docker inspect` output.

    Environment values, command lines, arbitrary labels and bind-mount source
    paths are read only to be discarded; none of them reach the snapshot.
    """
    labels = path(raw, 'Config', 'Labels') or {}
    host = raw.get('HostConfig') or {}
    image, service = path(raw, 'Config', 'Image') or '', labels.get('com.docker.compose.service') or ''
    image_name = image.rsplit('/', 1)[-1].split('@', 1)[0]
    engine = DATABASE.match(image_name) or DATABASE.match(service)
    if service and re.search(r'(?:^|[-_])(?:backup|migrate|migrator)(?:[-_]|$)', service):
        engine = None
    nano, quota, period = (number(host.get(key)) or 0 for key in ('NanoCpus', 'CpuQuota', 'CpuPeriod'))
    revision = labels.get('org.opencontainers.image.revision') or ''
    user = str(path(raw, 'Config', 'User') or '')
    return {
        'name': str(raw.get('Name', '')).lstrip('/'), 'image': image, 'image_id': raw.get('Image', ''),
        'created': raw.get('Created', ''), 'state': path(raw, 'State', 'Status') or 'unknown',
        'health': path(raw, 'State', 'Health', 'Status') or 'not configured',
        'project': labels.get('com.docker.compose.project') or '', 'service': service,
        'oneoff': labels.get('com.docker.compose.oneoff') == 'True',
        'revision': revision if re.fullmatch('[a-fA-F0-9]{7,64}', revision) else '',
        'ports': path(raw, 'NetworkSettings', 'Ports') or {},
        'mounts': [{'type': mount.get('Type', ''), 'name': mount.get('Name', ''),
                    'destination': mount.get('Destination', ''), 'writable': mount.get('RW') is True,
                    'docker_socket': mount.get('Source') in ('/var/run/docker.sock', '/run/docker.sock')}
                   for mount in raw.get('Mounts') or [] if isinstance(mount, dict)],
        'networks': sorted(name for name in (path(raw, 'NetworkSettings', 'Networks') or {}) if isinstance(name, str)),
        'database': engine[1].lower() if engine else '',
        'restart_count': number(raw.get('RestartCount')) or 0,
        'oom_killed': path(raw, 'State', 'OOMKilled') is True,
        'exit_code': number(path(raw, 'State', 'ExitCode')),
        'started_at': path(raw, 'State', 'StartedAt') or '',
        'restart_policy': path(host, 'RestartPolicy', 'Name') or 'no',
        'memory_limit': number(host.get('Memory')) or None,
        'memory_reservation': number(host.get('MemoryReservation')) or None,
        'cpu_limit': round(nano / 1e9, 3) if nano else (round(quota / period, 3) if quota > 0 and period else None),
        'cpu_shares': number(host.get('CpuShares')) or None,
        'pids_limit': number(host.get('PidsLimit')) if (number(host.get('PidsLimit')) or 0) > 0 else None,
        'isolation': {
            'network_mode': str(host.get('NetworkMode') or ''), 'privileged': host.get('Privileged') is True,
            'cap_add': sorted(str(item) for item in host.get('CapAdd') or []),
            'pid_mode': str(host.get('PidMode') or ''), 'ipc_mode': str(host.get('IpcMode') or ''),
            'readonly_rootfs': host.get('ReadonlyRootfs') is True,
            'no_new_privileges': any(str(item).startswith('no-new-privileges') and not str(item).endswith('false')
                                     for item in host.get('SecurityOpt') or []),
            'root_user': user.split(':', 1)[0] in ('', '0', 'root'),
        },
    }


def number(value, kind=int):
    return value if type(value) is kind else None


def container_inventory():
    ids = command('docker', 'container', 'ls', '--all', '--quiet', '--no-trunc').splitlines()
    if not all(re.fullmatch('[a-f0-9]{64}', value) for value in ids):
        raise ValueError('Unexpected container ID')
    containers = []
    for offset in range(0, len(ids), 50):
        output = command('docker', 'container', 'inspect', *ids[offset:offset + 50], allow_partial=True, timeout=15)
        document = json.loads(output) if output.strip() else []
        if not isinstance(document, list):
            raise ValueError('Unexpected inspect response')
        containers.extend(project_container(raw) for raw in document if isinstance(raw, dict))
    if len(containers) != len(ids):
        raise RuntimeError('Container inventory changed during collection')
    return sorted(containers, key=lambda row: row['name'])


def compose_projects():
    output = command('docker', 'compose', 'ls', '--all', '--format', 'json')
    return [{'name': row['Name'], 'status': row['Status'],
             'files': [item for item in str(row.get('ConfigFiles', '')).split(',') if item.startswith('/')][:8]}
            for row in json.loads(output)
            if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', row['Name'])]


def quantity(text):
    """Parse Docker's human sizes such as '12.5MiB' or '1.2kB'."""
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([A-Za-z]+)\s*', text or '')
    if not match or match[2] not in UNITS:
        return None
    return int(float(match[1]) * UNITS[match[2]])


def container_stats():
    output = command('docker', 'stats', '--no-stream', '--format', '{{json .}}', timeout=20)
    usage = {}
    for line in output.splitlines():
        row = json.loads(line)
        cpu, memory = row.get('CPUPerc', ''), str(row.get('MemUsage', '')).split(' / ', 1)[0]
        if not re.fullmatch(r'\d+(?:\.\d+)?%', cpu) or quantity(memory) is None:
            continue
        entry = {'cpu_percent': float(cpu[:-1]), 'memory_bytes': quantity(memory)}
        if str(row.get('PIDs', '')).isdigit():
            entry['pids'] = int(row['PIDs'])
        received, _, sent = str(row.get('NetIO', '')).partition(' / ')
        if quantity(received) is not None and quantity(sent) is not None:
            entry.update(net_rx_bytes=quantity(received), net_tx_bytes=quantity(sent))
        usage[row.get('Name', '')] = entry
    return usage


def host_network():
    rx = tx = 0
    for line in Path('/proc/net/dev').read_text().splitlines()[2:]:
        name, _, values = line.partition(':')
        if VIRTUAL_INTERFACES.match(name.strip()):
            continue
        fields = values.split()
        rx, tx = rx + int(fields[0]), tx + int(fields[8])
    return {'rx_bytes': rx, 'tx_bytes': tx}


def system_info(runtime=True):
    info = {'kernel': os.uname().release, 'architecture': os.uname().machine}
    try:
        for line in Path('/etc/os-release').read_text().splitlines():
            if line.startswith('PRETTY_NAME='):
                info['os'] = line.split('=', 1)[1].strip('"')[:80]
    except OSError:
        pass
    if runtime:
        for key, args in (('docker', ('docker', 'version', '--format', '{{.Server.Version}}')),
                          ('compose', ('docker', 'compose', 'version', '--short'))):
            try:
                value = command(*args).strip()
                if re.fullmatch(r'v?[0-9][0-9A-Za-z.+-]{0,40}', value):
                    info[key] = value
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
    return info


def volume_sizes():
    """Volume disk usage. Docker computes this by walking volumes, so callers cache it."""
    output = command('docker', 'system', 'df', '--verbose', '--format', '{{json .}}', timeout=60)
    document = json.loads(output)
    return {row['Name']: quantity(row.get('Size', '')) for row in document.get('Volumes') or []
            if isinstance(row, dict) and isinstance(row.get('Name'), str)}


def repository_inventory(roots):
    repos = []
    for root in roots:
        for directory, subdirs, files in os.walk(root, followlinks=False):
            path = Path(directory)
            depth = len(path.relative_to(root).parts)
            if '.git' not in subdirs and '.git' not in files:
                subdirs[:] = [
                    entry for entry in subdirs
                    if depth < 4 and not entry.startswith('.') and entry not in
                    ('node_modules', 'vendor', 'backups', 'data', 'storage')
                ]
                continue
            subdirs.clear()
            git = ('git', '-c', f'safe.directory={directory}', '-C', directory)
            try:
                commit = command(*git, 'rev-parse', '--verify', 'HEAD').strip()
            except RuntimeError:
                commit = ''
            try:
                remote = command(*git, 'config', '--local', '--get', 'remote.origin.url').strip()
            except RuntimeError:
                remote = ''
            match = REPOSITORY.fullmatch(remote)
            repos.append({'path': directory, 'commit': commit, 'repository': match[1].removesuffix('.git') if match else ''})
    return sorted(repos, key=lambda row: row['path'])


def cpu_ticks():
    ticks = [int(value) for value in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
    return sum(ticks), ticks[3] + ticks[4]


def resources():
    total, idle = cpu_ticks()
    time.sleep(0.25)
    current_total, current_idle = cpu_ticks()
    mem = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        label, _, value = line.partition(':')
        if label in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'):
            mem[label] = int(value.split()[0]) * 1024
    load = os.getloadavg()
    return {
        'cpu_percent': round(100 * (1 - (current_idle - idle) / max(1, current_total - total)), 1),
        'cpu_count': os.cpu_count(), 'load': list(load),
        'memory_total': mem['MemTotal'], 'memory_used': mem['MemTotal'] - mem['MemAvailable'],
        'swap_total': mem['SwapTotal'], 'swap_used': mem['SwapTotal'] - mem['SwapFree'],
        'uptime_seconds': int(float(Path('/proc/uptime').read_text().split()[0])),
    }


def filesystems():
    output = command('findmnt', '--json', '--list', '--output', 'TARGET,FSTYPE',
                     '--types', 'ext2,ext3,ext4,xfs,btrfs,zfs,f2fs,nfs,nfs4,cifs')
    disks = []
    for entry in json.loads(output).get('filesystems', []):
        target = entry['target']
        if target.startswith(('/proc/', '/sys/', '/run/', '/var/lib/docker/')):
            continue
        usage = shutil.disk_usage(target)
        disks.append({'path': target, 'type': entry['fstype'], 'used': usage.used, 'total': usage.total})
    return disks


def listeners():
    return [
        {'protocol': fields[0], 'address': fields[4]}
        for line in command('ss', '-H', '-lntu').splitlines()
        if len(fields := line.split()) >= 5
    ]


def system_services():
    return [
        {'name': fields[0], 'description': fields[4]}
        for line in command('systemctl', 'list-units', '--type=service', '--state=running',
                            '--no-legend', '--no-pager', '--plain').splitlines()
        if len(fields := line.split(maxsplit=4)) == 5
    ]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(entry):
    start = time.monotonic()
    origin = entry.get('origin', False)
    result = {'name': entry['name'], 'url': entry['url'], 'status': 'unreachable', 'code': None,
              'scope': 'Caddy origin' if origin else 'Public HTTPS'}
    try:
        if origin:
            host = urllib.parse.urlsplit(entry['url']).hostname
            code = command('curl', '--disable', '--silent', '--noproxy', '*', '--proto', '=https',
                           '--max-time', '4', '--resolve', f'{host}:443:127.0.0.1',
                           '--output', '/dev/null', '--write-out', '%{http_code}', '--url', entry['url'], timeout=5)
            result['code'] = int(code)
            result['status'] = 'healthy' if result['code'] in entry['expected'] else 'unexpected response'
        else:
            result.update(public_probe(entry))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return {**result, 'latency_ms': round(1000 * (time.monotonic() - start))}


def public_probe(entry):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        request = urllib.request.Request(entry['url'], headers={'User-Agent': 'VlyntroDeploy/1.0'})
        with opener.open(request, timeout=4) as response:
            code = response.status
    except urllib.error.HTTPError as error:
        with error:
            code = error.code
    return {'code': code, 'status': 'healthy' if code in entry['expected'] else 'unexpected response'}


def caddy_routes(container, caddyfile):
    output = command('docker', 'exec', container, 'caddy', 'adapt', '--config', caddyfile)
    document = json.loads(output)
    routes = {}

    def handlers(route):
        for item in route.get('handle', []):
            yield item
            for nested in item.get('routes', []):
                yield from handlers(nested)
            if 'handle' in item:
                yield from handlers(item)

    for server in document.get('apps', {}).get('http', {}).get('servers', {}).values():
        for route in server.get('routes', []):
            names = [host for match in route.get('match', []) for host in match.get('host', [])]
            upstreams = set()
            for handler in handlers(route):
                for upstream in handler.get('upstreams', []):
                    dial = upstream.get('dial', '')
                    if re.fullmatch(r'[A-Za-z0-9_.-]+:[0-9]{1,5}', dial):
                        upstreams.add(dial)
                if handler.get('handler') == 'file_server':
                    upstreams.add('Static files')
                if handler.get('handler') == 'static_response' and handler.get('status_code', 200) == 200:
                    upstreams.add('Caddy response')
            for name in names:
                if re.fullmatch(r'(?:\*\.)?[A-Za-z0-9.-]+', name):
                    routes.setdefault(name, set()).update(upstreams)
    return [{'name': name, 'upstream': ', '.join(sorted(upstreams))} for name, upstreams in sorted(routes.items())]


def recorded_deployments(sources):
    deployments = []
    for source in sources:
        with Path(source['path']).open('rb') as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - 64 * 1024)
            stream.seek(offset)
            if offset:
                stream.readline()
            for line in stream.read(64 * 1024).decode('ascii', errors='replace').splitlines()[-100:]:
                match = re.fullmatch(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) ([a-f0-9]{40})( rollback)?', line)
                if not match:
                    continue
                try:
                    at = dt.datetime.fromisoformat(match[1].replace('Z', '+00:00')).isoformat()
                except ValueError:
                    continue
                deployments.append({
                    'name': source['name'], 'at': at, 'revision': match[2],
                    'event': 'Recorded rollback' if match[3] else 'Recorded deployment',
                })
    return deployments


def read_config(path):
    config = json.loads(path.read_text())
    proxy = config.get('caddy')
    if proxy and (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', proxy['container'])
                  or not proxy['config'].startswith('/')):
        raise ValueError('Invalid Caddy source')
    domains = config.get('domains', [])
    probes = config.get('probes', [])
    if len(domains) > 100 or len(probes) > 24:
        raise ValueError('Too many domains or probes')
    for domain in domains:
        if not re.fullmatch(r'[A-Za-z0-9.-]+', domain['name']):
            raise ValueError('Invalid domain name')
    for entry in probes:
        url = urllib.parse.urlsplit(entry['url'])
        if (url.scheme != 'https' or url.hostname not in {item['name'] for item in domains}
                or url.username or url.password or url.port not in (None, 443) or url.query or url.fragment):
            raise ValueError('Probe needs a configured HTTPS domain and a path without credentials or a query')
        if type(entry.get('origin', False)) is not bool:
            raise ValueError('Invalid probe origin setting')
        if not entry['expected'] or any(type(code) is not int or not 200 <= code <= 599 for code in entry['expected']):
            raise ValueError('Invalid expected HTTP status')
    return config


def collect(config, runtime=True, sizes=None):
    snapshot = {
        'schema': 1, 'host': os.uname().nodename,
        'collected_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'errors': [], 'domains': [{key: row.get(key, '') for key in ('name', 'upstream')} for row in config.get('domains', [])],
    }
    sources = {
        'resources': resources, 'disks': filesystems, 'listeners': listeners, 'services': system_services,
        'network': host_network, 'system': lambda: system_info(runtime),
        'repositories': lambda: repository_inventory(config.get('repository_roots', ['/opt', '/srv', '/var/www'])),
        'deployments': lambda: recorded_deployments(config.get('deployment_logs', [])),
    }
    if runtime:
        if 'caddy' in config:
            sources['domains'] = lambda: caddy_routes(config['caddy']['container'], config['caddy']['config'])
        sources.update(containers=container_inventory, projects=compose_projects, volumes=lambda: [
            {'name': name, 'driver': driver, 'scope': scope, 'project': project}
            for line in command('docker', 'volume', 'ls', '--format',
                                '{{.Name}}\t{{.Driver}}\t{{.Scope}}\t{{.Label "com.docker.compose.project"}}').splitlines()
            for name, driver, scope, project in (line.split('\t'),)
        ])
    for key, get in sources.items():
        try:
            snapshot[key] = get()
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            snapshot['errors'].append(key)
    for row in snapshot.get('volumes', []):
        if sizes and isinstance(sizes.get(row['name']), int):
            row['size'] = sizes[row['name']]
    usage = {}
    if any(row['state'] == 'running' for row in snapshot.get('containers', [])):
        try:
            usage = container_stats()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            snapshot['errors'].append('container resource usage')
    for row in snapshot.get('containers', []):
        row.update(usage.get(row['name'], {}))
        row['databases'] = config.get('database_catalogs', {}).get(row['name'], []) if row['database'] else []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        snapshot['probes'] = list(pool.map(probe, config.get('probes', [])))
    return snapshot


def publish(path, snapshot):
    payload = (json.dumps(snapshot, ensure_ascii=True, separators=(',', ':')) + '\n').encode()
    if len(payload) > MAX_SNAPSHOT:
        raise ValueError('Inventory exceeds snapshot size limit')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
            os.fchmod(file.fileno(), 0o640)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--no-docker', action='store_true')
    args = parser.parse_args()
    snapshot = collect(read_config(args.config), runtime=not args.no_docker)
    if args.output:
        publish(args.output, snapshot)
    else:
        print(json.dumps(snapshot, ensure_ascii=True))


if __name__ == '__main__':
    main()
