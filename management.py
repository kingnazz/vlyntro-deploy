"""Server-rendered project cards and the operator workflow."""
import datetime
import urllib.parse

from control import ACTIONS
from dashboard import badge, esc, size


def options(values):
    return ''.join(f'<option value="{esc(value)}">{esc(label)}</option>' for value, label in values)


def post(token, route, fields, controls):
    inputs = ''.join(f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">' for key, value in
                     {'csrf': token, **fields}.items())
    return f'<form class="operator-form" method="post" action="/control/{route}">{inputs}{controls}</form>'


def cards(snapshot, overview, token):
    by_project = {}
    for row in snapshot.get('containers', []):
        if row['project']:
            by_project.setdefault(row['project'], []).append(row)
    projects = snapshot.get('projects')
    if projects is None:
        projects = [{'name': name} for name in sorted(by_project)]
    rows = []
    for project in projects:
        name = project['name']
        members = by_project.get(name, [])
        running = sum(member['state'] == 'running' for member in members)
        unhealthy = sum(member['health'] == 'unhealthy' for member in members)
        profile = overview.get('projects', {}).get(name, {})
        archived = name in overview.get('archives', ())
        state = ('archived' if archived else 'unhealthy' if unhealthy else 'running' if running else 'stopped') if members else 'unavailable'
        processes = [row['service'] for row in members if row['state'] == 'running' and row['service']]
        usage = [row for row in members if isinstance(row.get('memory_bytes'), int)]
        memory = size(sum(row['memory_bytes'] for row in usage)) if usage else '—'
        cpu = f"{sum(row.get('cpu_percent', 0) for row in usage):.1f}%" if usage else '—'
        choices = [(action, ACTIONS[action]) for action in profile.get('actions', []) if (action == 'restore') == archived]
        controls = []
        if choices:
            select = f'<label>Action<select name="action" aria-label="Action" required>{options(choices)}</select></label><button>Review</button>'
            controls.append(post(token, 'review', {'project': name}, select))
        if profile.get('logs'):
            controls.append(f'<a class="quiet-link" href="/?logs={urllib.parse.quote(name, safe="")}#service-logs">View service logs</a>')
        menu = '<details class="action-menu"><summary>Actions</summary>' + ''.join(controls) + '</details>' if controls else ''
        environment = 'Development' if profile.get('environment') == 'development' else 'Protected'
        rows.append(f'''<article class="project-card"><div class="project-top"><span class="project-icon" aria-hidden="true">
          <svg viewBox="0 0 22 22" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.6">
          <path d="M3 7l8-4 8 4-8 4-8-4zm0 4 8 4 8-4m-16 4 8 4 8-4"/></svg></span>{badge(state)}</div>
          <h3>{esc(name)}</h3><p>{esc(environment)} · {running} of {len(members)} containers running</p>
          <dl class="project-metrics"><div><dt>CPU</dt><dd>{cpu}</dd></div><div><dt>Memory</dt><dd>{memory}</dd></div></dl>
          <div class="project-bottom"><small>{esc(', '.join(processes)) or 'No active services'}</small>{menu}</div></article>''')
    return '<div class="project-grid">' + ''.join(rows) + '</div>' if rows else '<p>No Compose projects reported.</p>'


def confirmation(draft, token):
    if not draft:
        return ''
    action, project = draft['action'], draft['project']
    phrase = f'{action.upper()} {project}'
    explanations = {
        'archive': 'Stops the approved service and saves its configured data. The original container and volumes are retained.',
        'restore': 'Checks the archive package and resumes the original container. The existing volumes are reused.',
        'backup': 'Creates a private backup of the configured database or idle volumes.',
        'redeploy': 'Recreates the approved service from the reviewed local image digest.',
    }
    message = explanations.get(action, 'Applies this action to the approved service container.')
    form = post(token, 'confirm', {'id': draft['id']},
                f'<label>Type <code>{esc(phrase)}</code><input name="confirmation" required autocomplete="off"></label>'
                '<button>Confirm and queue</button><a class="quiet-link" href="/#projects">Cancel</a>')
    return f'<section class="confirm-panel" id="confirmation"><h2>{esc(ACTIONS[action])} {esc(project)}</h2><p>{esc(message)}</p>{form}</section>'


def time_label(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime('%b %d %H:%M UTC')


def activity(overview):
    rows = []
    for job in overview.get('jobs', []):
        name = ACTIONS.get(job['action'], job['action'])
        by = f' · {esc(job["actor"])}' if 'actor' in job else ''
        rows.append(f'''<li><div><strong>{esc(name)} · {esc(job["project"])}</strong>
          <small>{time_label(job["updated"])}{by}</small><small>{esc(job["detail"])}</small></div>{badge(job["status"])}</li>''')
    events = ''.join(f'<li><span>{esc(row["event"])} · {esc(row["project"])}<small>{esc(row["actor"])}</small></span>'
                     f'<small>{time_label(row["at"])}</small></li>' for row in overview.get('audit', []))
    audit = f'<details class="audit-log"><summary>Audit trail</summary><ul class="activity-list">{events}</ul></details>' if events else ''
    return f'<section id="operations"><h2>Operations</h2><ul class="activity-list">{"".join(rows) or "<li>No queued operations.</li>"}</ul>{audit}</section>'


def servers(host, overview, token, operator):
    registered = overview.get('servers', [])
    rows = ''.join(f'<li><span><strong>{esc(server["label"])}</strong><small>{esc(server["host"])} · '
                   f'{esc(server["environment"])}</small></span>{badge("pending enrollment")}</li>' for server in registered)
    local = f'<li><span><strong>{esc(host)}</strong><small>Local Linux collector</small></span>{badge("connected")}</li>' if host else ''
    forms = ''
    if operator:
        register = post(token, 'register', {},
                        '<label>Server ID<input name="host" required maxlength="253" placeholder="staging-01"></label>'
                        '<label>Display name<input name="label" required maxlength="60" placeholder="Staging VM"></label>'
                        '<label>Environment<select name="environment"><option>isolated</option><option>development</option></select></label>'
                        '<button>Register server</button>')
        templates = overview.get('projects', {})
        targets = [(server['host'], server['label']) for server in registered if server['environment'] == 'isolated']
        plan = ''
        if templates and targets:
            plan = post(token, 'migration', {},
                        f'<label>Source project<select name="project">{options((key, key) for key in templates)}</select></label>'
                        f'<label>Isolated destination<select name="destination">{options(targets)}</select></label>'
                        '<button>Save rehearsal plan</button>')
        else:
            plan = '<p>Register an isolated destination and review the source Compose project to start.</p>'
        forms = (f'<details><summary>Register a server</summary>{register}</details>'
                 f'<details><summary>Plan a migration</summary><p>Save a recovery rehearsal plan. The destination starts pending enrollment.</p>{plan}</details>')
    plans = ''.join(f'<li><strong>{esc(item["source"])} → {esc(item["destination"])}</strong>'
                    f'<small>{time_label(item["at"])} · Draft rehearsal</small></li>' for item in overview.get('migrations', []))
    if plans:
        forms += (f'<ul>{plans}</ul><ol class="rehearsal"><li>Confirm capacity and verify the off-host backup.</li>'
                  '<li>Restore the database and files on the isolated destination.</li><li>Run health checks and record rollback timing.</li>'
                  '<li>Record operator approval before planning a production cutover.</li></ol>')
    return f'<section id="fleet"><h2>Servers and migration</h2><ul class="activity-list">{local}{rows}</ul>{forms}</section>'


def render_management(snapshot, overview, token, operator=False, draft=None, logs=None, notice=''):
    snapshot = snapshot or {}
    overview = overview or {}
    if not snapshot and not overview:
        return ''
    message = f'<p class="notice" role="status">{esc(notice)}</p>' if notice else ''
    log_panel = (f'<section id="service-logs"><h2>Service logs</h2><pre>{esc(logs) or "No recent log lines."}</pre></section>'
                 if logs is not None else '')
    workflow = activity(overview) if overview else ''
    return (message + confirmation(draft, token) +
            '<section class="projects" id="projects"><div class="section-title"><div><h2>Compose projects</h2>'
            '<p>Services discovered on this server.</p></div><a class="quiet-link" href="#fleet">Servers</a></div>' +
            cards(snapshot, overview, token) + '</section>' + log_panel + workflow +
            servers(snapshot.get('host'), overview, token, operator))
