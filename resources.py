"""Declarative resource limits: validation, capacity analysis, recommendations and apply.

Limits live in a Deploy-managed Compose override listed in the project's file
set, so a plain ``docker compose up`` reproduces them after any redeploy.
The agent renders that file itself from a validated structured spec; no YAML
or Compose text is ever accepted from the controller or the web.
"""
import difflib
import hashlib
import json
import math
import os
import re
import secrets
import time
from pathlib import Path

import runtime
from control import ControlError

MiB = 1024 ** 2
GiB = 1024 ** 3
FIELDS = ('cpus', 'cpu_shares', 'mem_limit', 'mem_reservation', 'pids_limit')
LABELS = {'cpus': 'CPU limit', 'cpu_shares': 'CPU weight', 'mem_limit': 'Memory limit',
          'mem_reservation': 'Memory reservation', 'pids_limit': 'Process limit'}
MEMORY = re.compile(r'\s*(\d+(?:\.\d+)?)\s*(b|k|kb|kib|m|mb|mib|g|gb|gib)?\s*', re.I)
UNIT = {'b': 1, 'k': 1024, 'kb': 1024, 'kib': 1024, 'm': MiB, 'mb': MiB, 'mib': MiB, 'g': GiB, 'gb': GiB, 'gib': GiB}
HEADER = '# Managed by Vlyntro Deploy. Change these limits in the dashboard; manual edits are overwritten.\n'
MIN_SAMPLES_SPAN = 24 * 3600


def parse_memory(value):
    """Accept '512m', '1.5 GiB' or a byte count. Empty means 'inherit from the base file'."""
    if value in (None, ''):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    match = MEMORY.fullmatch(str(value))
    if not match:
        raise ControlError(f'Could not read the memory value "{str(value)[:20]}". Use a size such as 512m or 1.5g.')
    return int(float(match[1]) * UNIT[(match[2] or 'm').lower()])


def parse_number(value, kind):
    if value in (None, ''):
        return None
    try:
        number = kind(value)
    except (TypeError, ValueError) as error:
        raise ControlError(f'Could not read "{str(value)[:20]}" as a number') from error
    if isinstance(number, float) and not math.isfinite(number):
        raise ControlError('Enter a finite number')
    return number


def from_form(services, fields):
    """Build a spec from flat form fields named '<service>.<field>'."""
    spec = {}
    for service in services:
        spec[service] = {
            'cpus': parse_number(fields.get(f'{service}.cpus'), float),
            'cpu_shares': parse_number(fields.get(f'{service}.cpu_shares'), int),
            'mem_limit': parse_memory(fields.get(f'{service}.mem_limit')),
            'mem_reservation': parse_memory(fields.get(f'{service}.mem_reservation')),
            'pids_limit': parse_number(fields.get(f'{service}.pids_limit'), int),
        }
    return spec


def validate(spec, services, cpus, memory):
    """Raise ControlError for an invalid spec; return the normalized spec."""
    if not isinstance(spec, dict) or not spec or set(spec) - set(services):
        raise ControlError('Limits can only be set for the project’s managed services')
    clean = {}
    for service, values in spec.items():
        if not runtime.NAME.fullmatch(service) or not isinstance(values, dict) or set(values) - set(FIELDS):
            raise ControlError('Invalid resource specification')
        row = {key: values.get(key) for key in FIELDS}
        for key, value in row.items():
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
                raise ControlError(f'{service}: {LABELS[key]} must be a number')
        if row['cpus'] is not None:
            row['cpus'] = round(float(row['cpus']), 2)
            if not 0.05 <= row['cpus'] <= cpus:
                raise ControlError(f'{service}: CPU limit must be between 0.05 and {cpus} cores')
        if row['cpu_shares'] is not None and (int(row['cpu_shares']) != row['cpu_shares'] or not 2 <= row['cpu_shares'] <= 262144):
            raise ControlError(f'{service}: CPU weight must be a whole number from 2 to 262144 (default 1024)')
        for key, floor in (('mem_limit', 16 * MiB), ('mem_reservation', 4 * MiB)):
            if row[key] is not None:
                row[key] = int(row[key])
                if not floor <= row[key] <= memory:
                    raise ControlError(f'{service}: {LABELS[key]} must be between {floor // MiB} MiB and the host’s memory')
        if row['mem_limit'] and row['mem_reservation'] and row['mem_reservation'] > row['mem_limit']:
            raise ControlError(f'{service}: the reservation cannot exceed the memory limit')
        if row['pids_limit'] is not None and (int(row['pids_limit']) != row['pids_limit'] or not 16 <= row['pids_limit'] <= 65536):
            raise ControlError(f'{service}: process limit must be from 16 to 65536')
        clean[service] = row
    return clean


def size_text(value):
    return f'{value // MiB}m' if value % MiB == 0 else str(value)


def render(spec):
    """Deterministic override YAML. Sets both Compose forms so either base style merges cleanly."""
    lines = [HEADER, f'# spec {spec_digest(spec)}\n', 'services:' + (' {}\n' if not any(any(v is not None for v in row.values())
                                                                                     for row in spec.values()) else '\n')]
    for service in sorted(spec):
        row = spec[service]
        if all(value is None for value in row.values()):
            continue
        lines.append(f'  {service}:\n')
        limits, reservations = [], []
        if row['cpus'] is not None:
            lines.append(f'    cpus: {row["cpus"]:g}\n')
            limits.append(f'          cpus: "{row["cpus"]:g}"\n')
        if row['cpu_shares'] is not None:
            lines.append(f'    cpu_shares: {row["cpu_shares"]}\n')
        if row['mem_limit'] is not None:
            lines.append(f'    mem_limit: "{size_text(row["mem_limit"])}"\n')
            limits.append(f'          memory: "{size_text(row["mem_limit"])}"\n')
        if row['mem_reservation'] is not None:
            lines.append(f'    mem_reservation: "{size_text(row["mem_reservation"])}"\n')
            reservations.append(f'          memory: "{size_text(row["mem_reservation"])}"\n')
        if row['pids_limit'] is not None:
            lines.append(f'    pids_limit: {row["pids_limit"]}\n')
            limits.append(f'          pids: {row["pids_limit"]}\n')
        if limits or reservations:
            lines.append('    deploy:\n      resources:\n')
            if limits:
                lines += ['        limits:\n', *limits]
            if reservations:
                lines += ['        reservations:\n', *reservations]
    return ''.join(lines)


def parse_rendered(text):
    """The spec a file written by render() holds. Anything it does not recognise is ignored, never guessed."""
    spec, service = {}, None
    for line in text.splitlines():
        match = re.fullmatch(r'  ([a-z][a-z0-9_-]{0,62}):', line)
        if match:
            service = match[1]
            spec[service] = {key: None for key in FIELDS}
            continue
        match = re.fullmatch(r'    (cpus|cpu_shares|mem_limit|mem_reservation|pids_limit): "?([0-9.]+[a-z]?)"?', line)
        if service and match:
            key, value = match[1], match[2]
            spec[service][key] = (float(value) if key == 'cpus' else parse_memory(value) if key.startswith('mem')
                                  else int(value))
        elif not line.startswith('    '):
            service = None if not line.startswith('  ') else service
    return spec


def spec_digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:16]


def diff(before, after):
    return ''.join(difflib.unified_diff((before or '').splitlines(True), after.splitlines(True),
                                        'current override', 'proposed override', n=2))


def round_up(value, step):
    return int(math.ceil(value / step) * step)


def recommend(memory, cpu, pids, cpus):
    """Suggest limits from peak-preserving percentiles. Needs at least a day of samples."""
    if not memory or memory['span_seconds'] < MIN_SAMPLES_SPAN or memory['samples'] < 100:
        return None
    advice = {
        'mem_limit': max(64 * MiB, round_up(max(memory['p99'] * 1.3, memory['max'] * 1.15), 32 * MiB)),
        'mem_reservation': max(16 * MiB, round_up(memory['p50'], 16 * MiB)),
        'basis': f'{memory["samples"]} samples over {memory["span_seconds"] // 86400 or 1} days',
    }
    if cpu and cpu['samples'] >= 100:
        advice['cpus'] = min(float(cpus), max(0.1, math.ceil(cpu['p95'] / 100 * 2 * 20) / 20))
    if pids and pids['samples'] >= 100:
        advice['pids_limit'] = max(64, round_up(pids['max'] * 2, 16))
    return advice


def system_reserve(memory):
    """Memory held back for the kernel, page cache and host services."""
    return max(512 * MiB, int(memory * 0.06))


def analyze(snapshot, proposals, budgets, assignments, history=None):
    """Aggregate capacity before and after a proposal.

    ``proposals`` maps project to a validated spec. Returns blocking problems
    and warnings. Budgets are provisional planning figures: exceeding one
    warns but never blocks.
    """
    resources = snapshot.get('resources', {})
    total = resources.get('memory_total') or 0
    cpus = resources.get('cpu_count') or 1
    usable = total - system_reserve(total) if total else 0
    rows = [row for row in snapshot.get('containers', []) if row.get('state') == 'running' and not row.get('oneoff')]
    blocks, warnings = [], []

    def effective(row, proposed):
        spec = proposed.get(row.get('project'), {}).get(row.get('service'))
        limit, reserve, cpu = row.get('memory_limit'), row.get('memory_reservation'), row.get('cpu_limit')
        if spec:
            limit = spec['mem_limit'] if spec['mem_limit'] is not None else limit
            reserve = spec['mem_reservation'] if spec['mem_reservation'] is not None else reserve
            cpu = spec['cpus'] if spec['cpus'] is not None else cpu
        return limit, reserve, cpu

    def totals(proposed):
        limits = reserves = cpu_limits = 0
        unlimited = []
        groups = {}
        for row in rows:
            limit, reserve, cpu = effective(row, proposed)
            key = f'{row.get("project")}'
            group = assignments.get(key, '')
            if limit:
                limits += limit
                if group:
                    groups[group] = groups.get(group, 0) + limit
            else:
                unlimited.append(row['name'])
            reserves += reserve or 0
            cpu_limits += cpu or 0
        return {'limits': limits, 'reservations': reserves, 'cpu_limits': round(cpu_limits, 2), 'unlimited': unlimited,
                'groups': groups}

    before, after = totals({}), totals(proposals)
    measured = sum(row.get('memory_bytes') or 0 for row in rows)
    for project, spec in proposals.items():
        for service, values in spec.items():
            row = next((item for item in rows if item.get('project') == project and item.get('service') == service), None)
            used = (row or {}).get('memory_bytes') or 0
            if values['mem_limit'] is not None and used and values['mem_limit'] < used * 1.05:
                blocks.append(f'{service}: the {values["mem_limit"] // MiB} MiB limit is below current usage '
                              f'({used // MiB} MiB). The container would be killed when applied.')
            peak = ((history or {}).get((project, service)) or {}).get('mem')
            if values['mem_limit'] is not None and peak and values['mem_limit'] < peak['p99'] * 1.1:
                warnings.append(f'{service}: the memory limit leaves less than 10% headroom over the measured p99 '
                                f'({int(peak["p99"]) // MiB} MiB).')
            cpu_peak = ((history or {}).get((project, service)) or {}).get('cpu')
            if values['cpus'] is not None and cpu_peak and values['cpus'] * 100 < cpu_peak['p95']:
                warnings.append(f'{service}: the CPU limit is below the measured p95 '
                                f'({cpu_peak["p95"]:.0f}% of one core). Expect throttling.')
    if usable and after['reservations'] > usable:
        blocks.append(f'Memory reservations would total {after["reservations"] / GiB:.2f} GiB, more than the '
                      f'{usable / GiB:.2f} GiB available to containers.')
    if usable and after['limits'] > usable:
        warnings.append(f'Hard memory limits total {after["limits"] / GiB:.2f} GiB against {usable / GiB:.2f} GiB '
                        'usable. Limits may overcommit, but simultaneous peaks would exhaust memory.')
    if after['unlimited']:
        warnings.append(f'{len(after["unlimited"])} running containers have no memory limit: '
                        + ', '.join(sorted(after['unlimited'])[:6]) + ('…' if len(after['unlimited']) > 6 else ''))
    if after['cpu_limits'] > cpus * 2:
        warnings.append(f'CPU limits total {after["cpu_limits"]:g} cores on a {cpus}-core host.')
    budget_rows = []
    for name, amount in budgets:
        allocated_before, allocated_after = before['groups'].get(name, 0), after['groups'].get(name, 0)
        budget_rows.append({'name': name, 'budget': amount, 'before': allocated_before, 'after': allocated_after})
        if allocated_after > amount and allocated_after > allocated_before:
            warnings.append(f'{name} limits would total {allocated_after / GiB:.2f} GiB, over its provisional '
                            f'{amount / GiB:.0f} GiB planning budget.')
    return {'total': total, 'usable': usable, 'cpus': cpus, 'measured': measured, 'before': before, 'after': after,
            'budgets': budget_rows, 'blocks': blocks, 'warnings': warnings}


def current_spec(snapshot, project, services):
    """The limits Docker reports for each running service, as a spec."""
    spec = {}
    for service in services:
        row = next((item for item in snapshot.get('containers', [])
                    if item.get('project') == project and item.get('service') == service and not item.get('oneoff')), {})
        spec[service] = {'cpus': row.get('cpu_limit'), 'cpu_shares': row.get('cpu_shares'),
                         'mem_limit': row.get('memory_limit'), 'mem_reservation': row.get('memory_reservation'),
                         'pids_limit': row.get('pids_limit')}
    return spec


# Agent side ---------------------------------------------------------------

def host_capacity():
    memory = 0
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemTotal:'):
            memory = int(line.split()[1]) * 1024
    return os.cpu_count() or 1, memory


def file_digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return ''


def write_atomic(path, text):
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(4)}')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def resolved_limits(raw, services):
    document = json.loads(raw)['services']
    out = {}
    for service in services:
        entry = document.get(service, {})
        out[service] = {'cpus': float(entry['cpus']) if entry.get('cpus') is not None else None,
                        'cpu_shares': entry.get('cpu_shares'),
                        'mem_limit': int(entry['mem_limit']) if entry.get('mem_limit') is not None else None,
                        'mem_reservation': int(entry['mem_reservation']) if entry.get('mem_reservation') is not None else None,
                        'pids_limit': entry.get('pids_limit')}
    return out


def container_state(container):
    state = json.loads(runtime.docker('container', 'inspect', '--format', '{{json .State}}', container))
    restarts = json.loads(runtime.docker('container', 'inspect', '--format', '{{json .RestartCount}}', container))
    return state, restarts


def settle(project, services, seconds, interval=2):
    """Watch recreated services: `--wait` returns at the first healthy check, before a slow OOM."""
    containers = {service: runtime.container_id(project, service) for service in services}
    baseline = {service: container_state(container)[1] for service, container in containers.items()}
    deadline = time.monotonic() + seconds
    while True:
        for service, container in containers.items():
            state, restarts = container_state(container)
            if state.get('OOMKilled'):
                raise ControlError(f'{service} was killed for exceeding its memory limit')
            if state.get('Status') != 'running' or restarts > baseline[service]:
                raise ControlError(f'{service} stopped or restarted after the change')
            if (state.get('Health') or {}).get('Status') == 'unhealthy':
                raise ControlError(f'{service} became unhealthy after the change')
        if time.monotonic() >= deadline:
            return
        time.sleep(interval)


def apply_action(agent, command, rule):
    """Write the override, validate the merged project, recreate services and verify. Roll back on failure."""
    project, args = command['project'], command['args']
    cpus, memory = host_capacity()
    spec = validate(args.get('spec'), rule['services'], cpus, memory)
    target = Path(rule['resources_file'])
    if file_digest(target) != args.get('expected_sha256', ''):
        raise ControlError('The override changed since the preview. Review the limits again.')
    environments = ('development', 'staging', 'production')
    paths, _ = runtime.compose_profile(project, rule, environments, protected=set())
    base = json.loads(runtime.configuration(project, paths))['services']
    if set(spec) - set(base):
        raise ControlError('A service in the spec is missing from the Compose project')
    previous = target.read_text() if target.exists() else 'services: {}\n'
    text = render(spec)
    write_atomic(target, text)
    applied = False
    try:
        raw = runtime.configuration(project, paths)
        if not runtime.fingerprint_matches(raw, rule):
            raise ControlError('The override changed more than resource limits')
        resolved = resolved_limits(raw, spec)
        for service, values in spec.items():
            for key, value in values.items():
                if value is not None and resolved[service][key] != value:
                    raise ControlError(f'{service}: Compose resolved {key} differently than requested')
        services = sorted(spec)
        runtime.mutate(*runtime.command_prefix(project, paths), 'up', '--detach', '--no-deps', '--no-build',
                       '--pull', 'never', '--wait', '--wait-timeout', '90', '--', *services, timeout=150)
        applied = True
        settle(project, services, max(5, min(120, int(args.get('settle', 20)))))
    except Exception as error:
        write_atomic(target, previous)
        if applied or isinstance(error, runtime.OutcomeUnknown):
            try:
                runtime.mutate(*runtime.command_prefix(project, paths), 'up', '--detach', '--no-deps', '--no-build',
                               '--pull', 'never', '--wait', '--wait-timeout', '90', '--', *sorted(spec), timeout=150)
            except ControlError as rollback:
                raise runtime.OutcomeUnknown('Applying limits failed and the previous limits could not be restored. '
                                             'Check the services.') from rollback
            raise ControlError(f'Limits were rolled back: {error}') from error
        raise
    return {'override_sha256': file_digest(target), 'spec': spec, 'detail': 'Limits applied to ' + ', '.join(sorted(spec)),
            'at': int(time.time())}


# Controller wiring ---------------------------------------------------------

def budgets(executor):
    with executor.store.connection() as db:
        return [(row['name'], row['memory']) for row in db.execute('SELECT name, memory FROM budgets ORDER BY position')]


def setting(executor, key, default):
    with executor.store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def assignments(executor, server, policy):
    saved = setting(executor, 'budget_assignments', {})
    return {project: saved.get(f'{server}/{project}', rule.get('budget', '')) for project, rule in policy.items()}


def history(executor, server, snapshot, project=None, seconds=7 * 86400):
    metrics, out = executor.fleet.metrics, {}
    for row in snapshot.get('containers', []):
        if row.get('oneoff') or (project and row.get('project') != project):
            continue
        scope = 'c:' + row['name']
        out[(row.get('project'), row.get('service'))] = {
            metric: metrics.distribution(server, scope, name, seconds) for metric, name in
            (('mem', 'mem'), ('cpu', 'cpu'), ('pids', 'pids'))}
    return out


def managed_rule(executor, server, project):
    snapshot, policy, _ = executor.fleet.snapshot(server)
    rule = policy.get(project)
    if not snapshot or not rule or 'resources' not in rule['actions']:
        raise ControlError('Resource management is not approved for this project')
    return snapshot, policy, rule


def last_applied(executor, server, project):
    with executor.store.connection() as db:
        row = db.execute("SELECT spec FROM resource_specs WHERE server=? AND project=? AND status='applied' "
                         'ORDER BY at DESC LIMIT 1', (server, project)).fetchone()
    return json.loads(row[0]) if row else None


def review(executor, actor, server, project, args):
    snapshot, policy, rule = managed_rule(executor, server, project)
    resources = snapshot.get('resources', {})
    raw = args.get('spec') if isinstance(args.get('spec'), dict) else from_form(rule['services'], args.get('fields') or {})
    spec = validate(raw, rule['services'], resources.get('cpu_count') or 1, resources.get('memory_total') or 0)
    analysis = analyze(snapshot, {project: spec}, budgets(executor), assignments(executor, server, policy),
                       history(executor, server, snapshot, project))
    if analysis['blocks']:
        raise ControlError(' '.join(analysis['blocks']))
    previous = last_applied(executor, server, project)
    text = render(spec)
    preview = {'override': text, 'diff': diff(render(previous) if previous else '', text), 'analysis': analysis,
               'recreates': sorted(spec), 'spec': spec, 'file': 'Deploy-managed resources override'}
    return {'spec': spec, 'expected_sha256': rule.get('resources_sha256', '')}, preview


def completed(db, job, status, result):
    args = json.loads(job['args'] or '{}')
    detail = (db.execute('SELECT detail FROM jobs WHERE id=?', (job['id'],)).fetchone() or [''])[0]
    state = 'applied' if status == 'succeeded' else 'rolled back' if 'rolled back' in detail else status
    db.execute('INSERT OR REPLACE INTO resource_specs VALUES (?,?,?,?,?,?,?,?,?)',
               (job['id'], job['server'], job['project'], json.dumps(args.get('spec', {})), state, job['actor'],
                int(time.time()), job['id'], result.get('override_sha256', '')))


def overview_view(executor, actor, operator, request):
    servers = []
    plan = budgets(executor)
    for row in executor.fleet.servers():
        snapshot, policy, _ = executor.fleet.snapshot(row['host'])
        if not snapshot:
            servers.append({'server': row, 'analysis': None, 'projects': []})
            continue
        assigned = assignments(executor, row['host'], policy)
        projects = {}
        for item in snapshot.get('containers', []):
            if item.get('oneoff') or item.get('state') != 'running':
                continue
            entry = projects.setdefault(item.get('project') or item['name'], {
                'name': item.get('project') or item['name'], 'budget': assigned.get(item.get('project'), ''),
                'managed': 'resources' in (policy.get(item.get('project')) or {}).get('actions', []),
                'services': [], 'memory': 0, 'limit': 0, 'unlimited': 0})
            entry['services'].append({key: item.get(key) for key in ('service', 'name', 'memory_bytes', 'memory_limit',
                                                                      'memory_reservation', 'cpu_percent', 'cpu_limit',
                                                                      'pids', 'pids_limit', 'restart_count', 'oom_killed')})
            entry['memory'] += item.get('memory_bytes') or 0
            entry['limit'] += item.get('memory_limit') or 0
            entry['unlimited'] += 0 if item.get('memory_limit') else 1
        servers.append({'server': row, 'analysis': analyze(snapshot, {}, plan, assigned),
                        'projects': sorted(projects.values(), key=lambda item: -item['memory'])})
    with executor.store.connection() as db:
        changes = [dict(item) for item in db.execute(
            'SELECT id, server, project, status, actor, at FROM resource_specs ORDER BY at DESC LIMIT 20')]
    if not operator:
        for item in changes:
            item.pop('actor', None)
    return {'servers': servers, 'budgets': [{'name': name, 'memory': memory} for name, memory in plan], 'changes': changes}


def editor_view(executor, actor, operator, request):
    server, project = str(request.get('server', ''))[:63], str(request.get('project', ''))[:63]
    snapshot, policy, rule = managed_rule(executor, server, project)
    resources = snapshot.get('resources', {})
    stats = history(executor, server, snapshot, project)
    services = []
    for service in rule['services']:
        row = next((item for item in snapshot.get('containers', [])
                    if item.get('project') == project and item.get('service') == service and not item.get('oneoff')), {})
        usage = stats.get((project, service), {})
        services.append({'service': service, 'container': row.get('name', ''), 'state': row.get('state', 'missing'),
                         'current': current_spec(snapshot, project, [service])[service],
                         'memory_bytes': row.get('memory_bytes'), 'cpu_percent': row.get('cpu_percent'), 'pids': row.get('pids'),
                         'usage': usage,
                         'recommendation': recommend(usage.get('mem'), usage.get('cpu'), usage.get('pids'),
                                                     resources.get('cpu_count') or 1)})
    with executor.store.connection() as db:
        changes = [dict(item) for item in db.execute(
            'SELECT id, spec, status, actor, at FROM resource_specs WHERE server=? AND project=? ORDER BY at DESC LIMIT 12',
            (server, project))]
    for item in changes:
        item['spec'] = json.loads(item['spec'])
    return {'server': server, 'project': project, 'environment': rule['environment'], 'budget': rule.get('budget', ''),
            'services': services, 'changes': changes, 'host': {'cpus': resources.get('cpu_count'),
                                                               'memory': resources.get('memory_total')}}


def set_budget(executor, actor, request):
    name = str(request.get('name', ''))[:60]
    memory = parse_memory(request.get('memory'))
    if not memory or not 64 * MiB <= memory <= 1024 * GiB:
        raise ControlError('Enter a budget between 64 MiB and 1 TiB')
    with executor.store.connection(write=True) as db:
        if db.execute('UPDATE budgets SET memory=? WHERE name=?', (memory, name)).rowcount != 1:
            raise ControlError('Unknown budget group')
        executor.store.record(db, {'id': name, 'actor': actor, 'server': 'controller', 'project': name,
                                   'action': 'budget'}, 'updated', f'{memory / GiB:.2f} GiB')
    return name


def assign_budget(executor, actor, request):
    server, project, group = (str(request.get(key, ''))[:63] for key in ('server', 'project', 'group'))
    if group not in [name for name, _ in budgets(executor)] + ['']:
        raise ControlError('Unknown budget group')
    with executor.store.connection(write=True) as db:
        row = db.execute("SELECT value FROM settings WHERE key='budget_assignments'").fetchone()
        saved = json.loads(row[0]) if row else {}
        saved[f'{server}/{project}'] = group
        db.execute("INSERT OR REPLACE INTO settings VALUES ('budget_assignments', ?)", (json.dumps(saved),))
        executor.store.record(db, {'id': project, 'actor': actor, 'server': server, 'project': project,
                                   'action': 'budget assignment'}, 'updated', group or 'unassigned')
    return group


def install(executor, state_dir):
    executor.job_actions['resources'] = {'review': review, 'timeout': 600}
    executor.fleet.completions['resources'] = completed
    executor.views.update({'resources': overview_view, 'resource-editor': editor_view})
    executor.operator_routes.update({'budget': set_budget, 'budget-assign': assign_budget})
