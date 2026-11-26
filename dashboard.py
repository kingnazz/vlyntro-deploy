"""Render read-only inventory sections for the dashboard."""
import html
import math


def esc(value):
    return html.escape(str(value if value is not None else ''), quote=True)


def badge(value):
    color = {
        'live': 'green', 'healthy': 'green', 'running': 'green',
        'connected': 'green', 'succeeded': 'green', 'queued': 'amber', 'pending enrollment': 'amber', 'needs review': 'amber', 'failed': 'red', 'partial': 'amber', 'stale': 'amber', 'starting': 'amber', 'restarting': 'amber',
        'unhealthy': 'red', 'unreachable': 'red', 'unexpected response': 'red', 'unavailable': 'red',
    }.get(value, '')
    return f'<span class="pill {color}">{esc(value)}</span>'


def table(title, columns, rows, empty='None reported', section_id=''):
    headings = ''.join(f'<th scope="col">{esc(name)}</th>' for name in columns)
    body = ''.join('<tr>' + ''.join(f'<td>{cell}</td>' for cell in row) + '</tr>' for row in rows)
    if not body:
        body = f'<tr><td colspan="{len(columns)}">{esc(empty)}</td></tr>'
    return f'''<section id="{esc(section_id)}"><h2>{esc(title)}</h2>
      <div class="scroll" tabindex="0" role="region" aria-label="{esc(title)}"><table>
      <thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div></section>'''


def metric(label, value, detail=''):
    return f'<div class="metric"><small>{esc(label)}</small><b>{esc(value)}</b><small>{esc(detail)}</small></div>'


def size(value):
    if not isinstance(value, (float, int)):
        return '—'
    return f'{value / (1024 ** 3):.1f} GiB'


def usage(used, total):
    return f'{size(used)} / {size(total)}' if total else '—'


def utilization(label, used, total, detail):
    value = '—'
    if (isinstance(used, (float, int)) and isinstance(total, (float, int))
            and math.isfinite(used) and math.isfinite(total) and total > 0):
        amount = min(100, max(0, round(100 * used / total)))
        value = f'{amount}%'
        detail = (
            f'<meter min="0" max="100" low="70" high="90" optimum="0" value="{amount}" '
            f'aria-label="{esc(label)}"></meter><small>{esc(detail)}</small>'
        )
    else:
        detail = '<small>Unavailable</small>'
    return f'<div class="metric"><small>{esc(label)}</small><b>{value}</b>{detail}</div>'


def show_ports(ports):
    entries = []
    for internal, bindings in ports.items():
        if not bindings:
            entries.append(f'{internal} internal')
        for binding in bindings or ():
            ip = binding['HostIp']
            ip = f'[{ip}]' if ':' in ip else ip
            entries.append(f'{ip}:{binding["HostPort"]} → {internal}')
    return '<br>'.join(map(esc, entries)) or '—'


def time_label(value):
    return esc(value[:19].replace('T', ' ')) + ' UTC' if value else '—'


def section_empty(data, key):
    return 'Collection unavailable' if key in data['errors'] else 'None reported'


def render_host(snapshot, releases, status, projects=''):
    if snapshot is None:
        return '<div class="notice" role="status">The first host snapshot is unavailable. Check the collector.</div>'
    resources = snapshot.get('resources', {})
    disks = snapshot.get('disks', [])
    root = next((disk for disk in disks if disk['path'] == '/'), {})
    containers = snapshot.get('containers', [])
    domains = snapshot.get('domains', [])
    dbs = [row for row in containers if row['database']]
    applications = {
        row['project'] or row['name'] for row in containers
        if not row['database']
    }
    load = ' / '.join(f'{level:.2f}' for level in resources.get('load', []))
    uptime = resources.get('uptime_seconds')
    coverage = ''
    if snapshot['errors']:
        coverage = '<p>Collection unavailable for ' + ', '.join(map(esc, snapshot['errors'])) + '.</p>'
    if status == 'stale':
        coverage += '<p>Showing the last available snapshot. Current health and usage are unknown.</p>'
    checks = snapshot.get('probes', [])
    passing = sum(row['status'] == 'healthy' for row in checks)
    check_label = 'Last check results' if status == 'stale' else 'Application health'
    check_value = f'{passing}/{len(checks)}' if checks else '—'
    if checks:
        check_detail = f'{len(checks) - passing} need attention' if passing < len(checks) else 'All checks passed'
    else:
        check_detail = 'No checks configured'
    cards = ''.join((
        utilization('CPU', resources.get('cpu_percent'), 100,
                    f'Load average {load}' if load else ''),
        utilization('Memory', resources.get('memory_used'), resources.get('memory_total'),
                    usage(resources.get('memory_used'), resources.get('memory_total'))),
        utilization('Disk', root.get('used'), root.get('total'), usage(root.get('used'), root.get('total'))),
        f'<a class="metric metric-link" href="#health"><small>{check_label}</small>'
        f'<b>{check_value}</b><small>{check_detail} <span aria-hidden="true">↗</span></small></a>',
    ))
    probes = table('Application health', ('Application', 'Endpoint', 'Source', 'Result', 'HTTP', 'Latency'), (
        (esc(row['name']), esc(row['url']), esc(row.get('scope', '')), badge(row['status']), esc(row['code']) or '—', f'{row["latency_ms"]} ms')
        for row in checks
    ), 'No application endpoints configured', 'health')
    runtime = table('Containers', ('Container', 'Project / service', 'Image', 'Runtime', 'Docker health', 'Ports'), (
        (esc(row['name']), esc(' / '.join(filter(None, (row['project'], row['service'])))) or '—',
         esc(row['image']), badge(row['state']), badge(row['health']), show_ports(row['ports'])) for row in containers
    ), section_empty(snapshot, 'containers'), 'containers')
    releases = [
        (row['name'], '', row['at'], '', row['revision'], row['event'])
        for row in snapshot.get('deployments', [])
    ] + releases
    releases.sort(key=lambda row: row[2], reverse=True)
    history = table('Deployment history', ('Container', 'Runtime created', 'Recorded / observed', 'Image', 'Revision', 'Event'), (
        (esc(name), time_label(created), time_label(recorded), esc(image), f'<code>{esc(version)}</code>', esc(activity))
        for name, created, recorded, image, version, activity in releases[:50]
    ), 'No releases have been recorded or observed', 'history')
    history += '<p class="footnote">History combines configured deployment logs with container changes observed by the collector.</p>'
    repo = table('Repository checkouts', ('Path', 'GitHub repository', 'Checked-out revision'), (
        (esc(row['path']), esc(row['repository']) or '—', f'<code>{esc(row["commit"]) or "—"}</code>')
        for row in snapshot.get('repositories', [])
    ), section_empty(snapshot, 'repositories'))
    domain_table = table('Domains', ('Domain', 'Upstream'), (
        (esc(row['name']), esc(row['upstream']) or '—') for row in domains
    ), 'No domains configured', 'domains')
    project_table = table('Applications and services', ('Project', 'Container count', 'Running'), (
        (esc(name), count, running)
        for name in sorted({row['project'] or row['name'] for row in containers})
        if (count := sum((row['project'] or row['name']) == name for row in containers))
        for running in (sum((row['project'] or row['name']) == name and row['state'] == 'running' for row in containers),)
    ), section_empty(snapshot, 'containers'))
    database = table('Database services', ('Container', 'Engine', 'Databases', 'Runtime', 'Storage'), (
        (esc(row['name']), esc(row['database']), esc(', '.join(row.get('databases', []))) or '—', badge(row['state']),
         ', '.join(esc(mount['name'] or mount['destination']) for mount in row['mounts']) or '—') for row in dbs
    ), section_empty(snapshot, 'containers'))
    storage = table('Docker volumes and bind mounts', ('Volume / type', 'Container', 'Destination', 'Access'), (
        (esc(mount['name'] or mount['type']), esc(row['name']), esc(mount['destination']),
         'Read/write' if mount['writable'] else 'Read-only')
        for row in containers for mount in row['mounts']
    ), section_empty(snapshot, 'containers'))
    attached = {mount['name'] for row in containers for mount in row['mounts'] if mount['type'] == 'volume'}
    volumes = table('Docker volume inventory', ('Volume', 'Driver', 'Scope', 'Attachment'), (
        (esc(row['name']), esc(row['driver']), esc(row['scope']),
         ('Attached' if row['name'] in attached else 'Unattached') if 'containers' in snapshot else 'Unknown')
        for row in snapshot.get('volumes', [])
    ), section_empty(snapshot, 'volumes'))
    filesystems = table('Host storage', ('Mount', 'Filesystem', 'Used / total'), (
        (esc(row['path']), esc(row['type']), usage(row['used'], row['total'])) for row in disks
    ), section_empty(snapshot, 'disks'))
    ports = table('Host listeners', ('Protocol', 'Bind address and port'), (
        (esc(row['protocol']), esc(row['address'])) for row in snapshot.get('listeners', [])
    ), section_empty(snapshot, 'listeners'))
    services = table('Running system services', ('Service', 'Description'), (
        (esc(row['name']), esc(row['description'])) for row in snapshot.get('services', [])
    ), section_empty(snapshot, 'services'))
    return f'''<div class="host-strip" role="status"><div class="status-line"><strong>{esc(snapshot['host'])}</strong>{badge(status)}<span>Snapshot taken {time_label(snapshot['collected_at'])}</span></div>{coverage}</div>
      <section class="metrics" aria-label="Host resources">{cards}</section>
      <p class="footnote">{f'Uptime {uptime // 86400}d {uptime % 86400 // 3600}h · ' if uptime is not None else ''}
      Swap {usage(resources.get('swap_used'), resources.get('swap_total'))} ·
      {len(applications) if 'containers' in snapshot else '—'} application groups · {len(domains)} domains</p>
      {projects}{probes}{history}{runtime}
      <details id="inventory" class="inventory-details">
        <summary><strong>Infrastructure inventory</strong><small>Domains, repositories, databases, storage and ports</small></summary>
        {project_table}{domain_table}{repo}{database}{storage}{volumes}{filesystems}{ports}{services}
      </details>'''''''''
