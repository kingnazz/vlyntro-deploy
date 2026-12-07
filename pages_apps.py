"""Applications: the list, the deployment wizard and the management page. Server-rendered, no JavaScript."""
from charts import esc
import charts
from pages import (APP_TABS, RANGE_SECONDS, button, check, empty, field, form, menu_link, phrase_field, pick, radios, range_picker,
                   row_menu, select, status, tab_bar, uptime_panel, when)

CATEGORY = {'crm': 'CRM', 'website': 'Website', 'app': 'Application'}
ENVIRONMENT = {'production': 'Production', 'demo': 'Demo', 'development': 'Development'}
KIND_WORDS = {'production': 'Production', 'demo': 'Demo', 'development': 'Development'}
STEP_LABELS = {'provision': 'Install', 'dns': 'Domain', 'https': 'HTTPS and health', 'backups': 'Backups', 'run': 'Run'}
HISTORY_WORDS = {'deploy': 'Deployed', 'update': 'Updated', 'rollback': 'Rolled back', 'configure': 'Settings changed',
                 'archive': 'Archived', 'unarchive': 'Unarchived', 'health': 'Health check', 'pause': 'Paused', 'resume': 'Resumed',
                 'go-live': 'Went live'}
STEP_TONES = {'done': 'done', 'running': 'in progress', 'pending': 'pending', 'failed': 'failed', 'skipped': 'skipped'}


def domain(app):
    hosts = list(app.get('hostnames', {}).values())
    return hosts[0] if hosts else ''


def health_word(value):
    return {'healthy': status('healthy', 'Healthy'), 'unhealthy': status('unhealthy', 'Unhealthy')}.get(value, '')


def app_list(data, operator, other=''):
    apps = data.get('apps', [])
    labels = data.get('servers', {})
    action = '<div class="actions"><a class="button button-primary" href="/applications/new">Deploy an application</a></div>' if operator else ''
    def actions(app):
        host = domain(app)
        base = f'/applications/{app["id"]}'
        return row_menu(app.get('name') or app['company'], [
            menu_link('Open', base), menu_link('Visit site', f'https://{host}', True) if host else '',
            menu_link('Metrics', f'{base}/metrics'), menu_link('Settings', f'{base}/settings') if operator else '', menu_link('Activity', f'{base}/activity'),
            menu_link('Server', f'/servers/{app["server"]}')])
    rows = ''.join(f'''<tr><th scope="row"><a class="app-name" href="/applications/{esc(app["id"])}"><strong>{esc(app.get("name") or app["company"])}</strong>
        <span>{esc(app.get("project", ""))}</span></a></th>
        <td>{esc(CATEGORY.get(app["category"], "Application"))}</td><td>{esc(KIND_WORDS.get(app["kind"], app["kind"].capitalize()))}</td>
        <td class="cell-mono">{esc(domain(app) or "—")}</td><td>{esc(labels.get(app["server"], app["server"]))}</td>
        <td><span class="app-state">{status(app["status"])}{health_word(app["health"])}</span></td><td class="cell-menu">{actions(app)}</td></tr>''' for app in apps)
    listing = (f'<div class="table-card"><table class="resources"><thead><tr><th scope="col">Name</th><th scope="col">Type</th><th scope="col">Environment</th>'
               f'<th scope="col">Domain</th><th scope="col">Server</th><th scope="col">Status</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>'
               f'<tbody>{rows}</tbody></table></div>' if rows else
               empty('Nothing deployed yet', 'Deploy a CRM, a website or an application from a package.',
                     '<a class="button button-primary" href="/applications/new">Deploy an application</a>' if operator else ''))
    others = (f'<details class="band"><summary>Everything running on your servers</summary><p>What each server reports, including software '
              f'Deploy doesn’t manage.</p>{other}</details>' if other else '')
    return f'''<section class="hero"><h1>Applications</h1><p class="lede">Everything Deploy runs for customers and for Vlyntro.</p>{action}</section>
      {listing}{others}'''


# The wizard -------------------------------------------------------------------------------------------------

def choose_template(data):
    groups = {}
    latest = {}
    for item in data.get('templates', []):
        latest.setdefault(item['name'], item)  # Newest first.
    for item in latest.values():
        groups.setdefault(item['category'], []).append(item)
    cards = ''
    for key in ('crm', 'website', 'app'):
        for item in groups.get(key, []):
            cards += (f'<a class="choice-card" href="/applications/new?template={esc(item["name"])}"><strong>{esc(item["title"])}</strong>'
                      f'<span>{esc(CATEGORY[key])} · version {esc(item["version"])}{" · includes a database" if item.get("database") else ""}</span></a>')
    if not cards:
        return empty('No packages yet', 'Connect a GitHub repository or register a package under Settings.',
                     '<a class="button button-primary" href="/settings#packages">Open settings</a>')
    return (f'<div class="choices-grid">{cards}</div>'
            '<p class="muted">Another repository? Connect it under <a class="text-link" href="/settings#packages">Settings</a>; '
            'its CI publishes the package and Deploy never builds on a server.</p>')


def wizard(data, customers, servers, provisions, query, token, values=None, operator=True):
    values = values or {}
    value = values.get
    chosen = value('template') or query.get('template', [''])[0][:40]
    intro = '<section class="hero"><p class="crumb"><a href="/applications">Applications</a></p><h1>Deploy an application</h1>'
    item = next((entry for entry in data.get('templates', []) if entry['name'] == chosen), None)
    if item is None:
        github = ('<div class="actions"><a class="button button-primary" href="/applications/new?source=github">'
                  'Deploy from GitHub</a></div>') if operator else ''
        return intro + '<p class="lede">Choose what to deploy.</p>' + github + '</section>' + choose_template(data)
    environment = value('environment') or query.get('environment', ['production'])[0]
    options = [(row['host'], f'{row["label"]} ({row["host"]})') for row in servers]
    options += [(f'purchase:{row["id"]}', f'{row["label"]}: being bought, deploys when ready')
                for row in provisions.get('provisions', []) if row['status'] in ('approved', 'creating', 'created')]
    server_field = (select('Server', 'server', [('', 'Choose a server')] + options, value('server', ''), required=True,
                           hint='Online servers that accept applications, and servers being bought')
                    if options else '<p>No server is ready. <a class="text-link" href="/servers/new">Add a server</a> first.</p>')
    zones = ', '.join(zone['zone'] for zone in data.get('zones', []))
    dns_hint = (f'DNS is created automatically for {zones}. Other domains: Deploy shows the record to add and waits for it.'
                if zones else 'Deploy shows the DNS record to add and waits until it points to the server.')
    ticked = '' if values else 'on'  # An unticked box submits nothing: after an error, keep it unticked.
    modules = ''.join(check(label, f'module.{key}', value(f'module.{key}', ticked) == 'on')
                      for key, label in (item.get('modules') or {}).items())
    color = next((key for key, spec in (item.get('branding') or {}).items() if spec.get('type') == 'color'), None)
    brand = field('Brand colour', f'branding.{color}', value(f'branding.{color}', '#2A6F4E'), 'color') if color else ''
    controls = (f'<input type="hidden" name="template" value="{esc(item["name"])}"><input type="hidden" name="version" value="{esc(item["version"])}">'
                + '<div class="grid-2">' + field('Short name', 'slug', value('slug', ''), required=True, ident=True,
                                                 hint='Lowercase letters and hyphens, for example northwind', attrs='maxlength="30"')
                + select('Customer', 'customer', [('', 'Vlyntro (internal)')] + [(row['id'], row['company']) for row in customers.get('customers', [])],
                         value('customer', query.get('customer', [''])[0])) + '</div>'
                + radios('Environment', 'environment', [('production', 'Production', 'Starts staged: email and background jobs stay off until you approve go-live.'),
                                                        ('demo', 'Demo', 'Sample data, an access gate and no outbound email.'),
                                                        ('development', 'Development', 'For testing. No outbound email.')], environment)
                + server_field
                + field('Domain', 'domain', value('domain', ''), ident=True, hint=dns_hint + ' Leave empty for a Vlyntro address.',
                        attrs='inputmode="url" placeholder="crm.northwind.example"')
                + check('Create DNS records automatically', 'dns', value('dns', ticked) == 'on', 'Only for domains in a connected Cloudflare zone')
                + radios('Size', 'size', [('small', 'Small', 'Half the package’s default memory and CPU'), ('standard', 'Standard', 'The package’s defaults'),
                                          ('large', 'Large', 'Twice the defaults')], value('size', 'standard'))
                + select('Backups', 'backups', [('daily', 'Daily'), ('six-hourly', 'Every six hours'), ('off', 'None (not for production)')],
                         value('backups', 'daily' if environment == 'production' else 'off'))
                + field('Owner login email', 'login_email', value('login_email', ''), 'email', hint='The first account in the application')
                + (f'<fieldset class="choices"><legend>Modules</legend>{modules}</fieldset>' if modules else '') + brand
                + f'<p class="muted">{esc(item["title"])} {esc(item["version"])}' + (' includes its own PostgreSQL database, created empty and migrated.'
                                                                                      if item.get('database') else ' has no database.') + '</p>'
                + f'<div class="actions">{button("Deploy " + item["title"])}</div>')
    return (intro + f'<p class="lede">{esc(item["title"])} {esc(item["version"])}. Deploy installs it, sets up the domain and HTTPS, '
            'checks it is healthy and turns on backups.</p></section>'
            + f'<section class="panel">{form("app-deploy", token, {}, controls, "/applications/new", "stack")}</section>')


# Managing one application ------------------------------------------------------------------------------------

def repository_form(token, values):
    fields = ('<div class="grid-2">'
              + field('GitHub owner', 'owner', values.get('owner', ''), required=True, ident=True, attrs='maxlength="39"')
              + field('Repository', 'repo', values.get('repo', ''), required=True, ident=True, attrs='maxlength="100"')
              + field('Branch', 'branch', values.get('branch', 'main'), required=True, ident=True, attrs='maxlength="100"')
              + field('Application directory', 'root', values.get('root', ''), ident=True,
                      hint='Leave empty for the repository root.', attrs='maxlength="160"')
              + '</div>'
              + field('GitHub read token', 'token', '', 'password', hint='Required for private repositories.', attrs='autocomplete="off"')
              + f'<div class="actions">{button("Review release")}</div>')
    return ('<section class="hero"><p class="crumb"><a href="/applications/new">Deploy an application</a></p>'
            '<h1>Deploy from GitHub</h1><p class="lede">Review a Next.js or static Vite release built by your approved Mac Studio workflow.</p></section>'
            f'<section class="panel">{form("repository-review", token, {}, fields, "/applications/new", "stack")}</section>')


def repository_update_confirm(data, token):
    current = data['current']
    back = f'/applications/new/{data["review"]}'
    fields = (f'<p>Deploy stops the running release, starts this one and checks its health. If it does not come up healthy, '
              f'the current release starts again. Runtime variables and the staging address are kept.</p>'
              + phrase_field(f'UPDATE {current["project"]}', 'update')
              + f'<div class="actions">{button("Update staging")}'
              f'<a class="button button-quiet" href="/applications/{esc(current["instance"])}">Cancel</a></div>')
    return form('repository-update', token, {'review': data['review'], 'instance': current['instance']}, fields, back, 'stack')


def repository_confirm(data, token, values):
    back = f'/applications/new/{data["review"]}'
    servers = [(item['host'], item['label']) for item in data['servers']]
    fields = (
        '<div class="grid-2">'
        + field('Application name', 'slug', values.get('slug', ''), required=True, ident=True, attrs='maxlength="30"')
        + select('Staging server', 'server', [('', 'Choose a server')] + servers, values.get('server', ''), required=True)
        + '</div>'
        + field('Custom hostname', 'domain', values.get('domain', ''), ident=True,
                hint='Optional. Add its DNS record at your provider. The automatic staging URL is included.',
                attrs='inputmode="url" maxlength="200"')
        + radios('Resources', 'size', [('small', 'Small', 'Half the package’s CPU and memory'),
                                       ('standard', 'Standard', 'The package’s defaults'),
                                       ('large', 'Large', 'Twice the package’s CPU and memory')], values.get('size', 'standard'))
        + f'<div class="actions">{button("Deploy to staging")}</div>')
    current = data.get('current') or {}
    if current:
        fields = repository_update_confirm(data, token)
    elif not servers:
        fields = '<p>No staging agent is ready. Enable repository staging on an enrolled non-production server.</p>'
    else:
        fields = form('repository-deploy', token, {'review': data['review']}, fields, back, 'stack')
    link = f'https://github.com/{esc(data["repository"])}/actions/runs/{data["run"]}'
    crumb = (f'<a href="/applications/{esc(current["instance"])}">{esc(current["project"])}</a>' if current else
             '<a href="/applications/new?source=github">Deploy from GitHub</a>')
    running = (f'<dt>Running now</dt><dd><code translate="no">{esc(current["version"])}</code></dd>' if current else '')
    return (f'<section class="hero"><p class="crumb">{crumb}</p>'
            f'<h1>{"Review update" if current else "Review release"}</h1>'
            f'<p class="lede"><span translate="no">{esc(data["repository"])}</span> on {esc(data["branch"])}, '
            f'{esc(data.get("framework_label") or "Next.js")}</p></section>'
            f'<section class="panel"><dl class="release-review">{running}'
            f'<dt>{"New commit" if current else "Commit"}</dt><dd><code translate="no">{esc(data["revision"])}</code></dd>'
            f'<dt>Application directory</dt><dd>{esc(data["root"] or "Repository root")}</dd>'
            f'<dt>Linux AMD64 image</dt><dd><code translate="no">{esc(data["image"])}</code></dd>'
            f'<dt>Build</dt><dd><a class="text-link" href="{link}">Successful Mac Studio run</a></dd></dl>{fields}</section>')


def domains_section(data):
    items = []
    for item in data.get('domains', []):
        host = esc(item['host'])
        label = f'<a class="text-link" href="https://{host}">{host}</a>' if item['ready'] else host
        items.append(f'<li><div><strong>{label}</strong><span>{esc(item["kind"])}</span></div>'
                     f'<dl><div><dt>DNS</dt><dd>{esc(item["dns"])}</dd></div>'
                     f'<div><dt>SSL</dt><dd>{esc(item["ssl"])}</dd></div></dl></li>')
    listing = f'<ul class="domain-list">{"".join(items)}</ul>' if items else '<p class="muted">No domains assigned.</p>'
    return f'<section class="band" id="domains"><h2>Domains</h2>{listing}</section>'


def release_section(data, token, operator):
    """Where the running build came from, the releases this application has run, and how to move to a new commit."""
    source, app = data['repository'], data['app']
    run = lambda item: f'https://github.com/{esc(item["repository"])}/actions/runs/{int(item["run"])}'
    facts = (f'<dl class="release-review"><dt>Repository</dt><dd><span translate="no">{esc(source["repository"])}</span>, '
             f'{esc(source["branch"])}{", " + esc(source["root"]) if source.get("root") else ""}</dd>'
             f'<dt>Framework</dt><dd>{esc(data.get("framework", ""))}</dd>'
             f'<dt>Commit</dt><dd><code translate="no">{esc(source["revision"])}</code></dd>'
             f'<dt>Image</dt><dd><code translate="no">{esc(source["image"])}</code></dd>'
             f'<dt>Build</dt><dd><a class="text-link" href="{run(source)}">Mac Studio run {int(source["run"])}</a></dd></dl>')
    rows = ''.join(f'<tr><th scope="row"><code translate="no">{esc(item["revision"][:12])}</code></th>'
                   f'<td><a class="text-link" href="{run(item)}">Run {int(item["run"])}</a></td>'
                   f'<td><code translate="no">{esc(item["image"].split("@")[-1][:19])}</code></td>'
                   f'<td>{status("online", "Running") if item["current"] else ""}</td></tr>' for item in data.get('releases', []))
    table = (f'<h3>Releases</h3><div class="scroll"><table><thead><tr><th scope="col">Commit</th><th scope="col">Build</th>'
             f'<th scope="col">Image digest</th><th scope="col"><span class="sr-only">State</span></th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>') if len(data.get('releases', [])) > 1 else ''
    update = ''
    if operator and app['status'] in ('active', 'staged'):
        hidden = {'owner': source['repository'].split('/')[0], 'repo': source['repository'].split('/')[1],
                  'branch': source['branch'], 'root': source.get('root', ''), 'instance': app['id']}
        update = ('<details><summary>Deploy a new commit</summary><p>Deploy checks the latest successful Mac Studio build of '
                  f'{esc(source["branch"])} and shows it for review before anything changes.</p>'
                  + form('repository-review', token, hidden,
                         field('GitHub read token', 'token', '', 'password', hint='Only for private repositories.',
                               attrs='autocomplete="off"')
                         + f'<div class="actions">{button("Review new commit", "secondary")}</div>',
                         f'/applications/{app["id"]}', 'stack') + '</details>')
    return f'<section class="band" id="release"><h2>Release</h2>{facts}{table}{update}</section>'


def steps_list(deployment):
    items = ''.join(f'<li class="step {"done" if step["status"] in ("done", "skipped") else "current" if step["status"] == "running" else "todo"}">'
                    f'<span class="mark" aria-hidden="true"></span><span class="name">{esc(STEP_LABELS.get(step["key"], step["key"]))}</span>'
                    f'{status(STEP_TONES.get(step["status"], step["status"]), step["status"].capitalize())}'
                    f'{"<span class=muted>" + esc(step["detail"]) + "</span>" if step.get("detail") else ""}</li>'
                    for step in deployment['steps'])
    return f'<ol class="deploy-steps">{items}</ol>'


def app_page(data, token, operator, tab=None):
    """One application. tab picks Overview, Metrics, Settings or Activity; None shows every section."""
    app = data['app']
    host = domain(app)
    name = app['project'].removeprefix('dev-') if data.get('repository') else app['company']
    base = f'/applications/{app["id"]}'
    back = base
    running = next((item for item in data['deployments'] if item['kind'] == 'deploy' and item['status'] == 'running'), None)
    failed = next((item for item in data['deployments'][:1] if item['status'] in ('failed', 'needs review')), None)
    progress = ''
    if running:
        progress = f'<section class="panel panel-accent"><h2>Deploying</h2>{steps_list(running)}</section>'
    elif failed:
        progress = (f'<section class="panel panel-danger"><h2>{esc(HISTORY_WORDS.get(failed["kind"], failed["kind"]))} did not finish</h2>'
                    f'{steps_list(failed)}</section>')
    link = (f'<a class="text-link" href="#domains">{esc(host)}</a>' if data.get('repository') else
            f'<a class="text-link" href="https://{esc(host)}" rel="noopener">{esc(host)}</a>') if host else 'No domain'
    facts = [('Status', status(app['status'])), ('Environment', esc(KIND_WORDS.get(app['kind'], app['kind']))),
             ('Version', esc(app['version'])),
             ('Server', f'<a class="text-link" href="/servers/{esc(app["server"])}">{esc(data.get("server_label", app["server"]))}</a>'),
             ('Database', esc('PostgreSQL' if data.get('database') else 'None')),
             ('Backups', esc(f'Every {data["backups"]["every"] // 3600} h, last {when(data["backups"]["latest"])}') if data['backups']['every']
              else status('unprotected', 'Off') if app['kind'] == 'production' else 'Off')]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    launch, controls = '', ''
    if operator and app['status'] in ('active', 'staged', 'suspended', 'archived'):
        launch = go_live(data, token, back)
        controls = management(data, token, f'{base}/settings' if tab else back)
    if tab == 'settings' and not controls:
        controls = empty('Nothing to change here', 'Operators can change settings, versions and the application’s state.')
    history = ''.join(f'<tr><td>{esc(when(item["created"]))}</td><th scope="row">{esc(HISTORY_WORDS.get(item["kind"], item["kind"]))}</th>'
                      f'<td>{status(STEP_TONES.get(item["status"], item["status"]), item["status"].capitalize())}</td><td>{esc(item["detail"])}</td><td>{esc(item.get("actor", ""))}</td></tr>'
                      for item in data['deployments'])
    usage = data.get('usage')
    sections = [('overview', progress), ('overview', f'<dl class="facts facts-band">{dl}</dl>'),
                ('overview', uptime_panel((usage or {}).get('uptime'), name, 'running')), ('metrics', usage_section(usage, tab)),
                ('overview', release_section(data, token, operator) if data.get('repository') else ''), ('overview', domains_section(data)),
                ('overview', launch), ('settings', controls),
                ('activity', f'''<section class="band"><h2>History</h2>{f'<div class="scroll"><table><thead><tr><th scope="col">When</th><th scope="col">Change</th><th scope="col">Result</th><th scope="col">Detail</th><th scope="col">By</th></tr></thead><tbody>{history}</tbody></table></div>' if history else '<p class="muted">Nothing yet.</p>'}</section>''')]
    tabs = tab_bar(base, APP_TABS, tab) if tab else ''
    return f'''<section class="hero"><p class="crumb"><a href="/applications">Applications</a></p><h1>{esc(name)}</h1>
      <p class="lede">{esc(data["title"])} · {link}</p>{tabs}</section>{pick(sections, tab)}'''


def usage_section(usage, tab):
    """CPU and memory of every container in the application together, from the samples its server's agent reports."""
    if not usage:
        return empty('No metrics yet', 'Charts appear once the application’s containers are running and reporting.') if tab == 'metrics' else ''
    seconds, series = RANGE_SECONDS[usage['range']], usage['series']
    head = f'<section class="band"><div class="band-head"><h2>Resource use</h2>{range_picker(usage["range"])}</div>'
    if not series.get('cpu') and not series.get('mem'):
        return (head + '<p class="muted">No samples in this range yet. The 7 and 30 day views fill in from 15-minute summaries; '
                'pick 24 hours for the latest minutes, or check that the application is running.</p></section>')
    return (head + '<p class="band-note">All of the application’s containers together. Network traffic is measured per server, on the server’s Metrics tab.</p>'
            '<div class="chart-grid">'
            + charts.area_chart('app-cpu', 'CPU', series.get('cpu', []), seconds, 'percent')
            + charts.area_chart('app-mem', 'Memory', series.get('mem', []), seconds, 'bytes')
            + '</div></section>')


def go_live(data, token, back):
    """The step that takes a staged application live: on the Overview tab, where the operator looks first."""
    app = data['app']
    instance = {'instance': app['id']}
    blocks = []
    if app['status'] == 'staged' and app['spec'].get('promotion'):
        blocks.append('<section class="panel panel-accent"><h2>Go live</h2><p>This CRM came from a demo. Go live from its promotion, '
                      'which also retires the demo.</p>'
                      f'<a class="button button-primary" href="/promotions/{esc(app["spec"]["promotion"])}#stage-go-live">Open the promotion</a></section>')
    elif app['status'] == 'staged':
        missing = [item['label'] for item in data['secrets'] if item['required'] and not item['set']]
        blocks.append('<section class="panel panel-accent"><h2>Go live</h2>'
                      + (f'<p>Set these first: {esc(", ".join(missing))}. <a class="text-link" href="{esc(back)}/settings">Open settings</a></p>' if missing else
                         '<p>Email, background jobs and webhooks start. A recovery point is taken first.</p>'
                         + form('app-go-live', token, instance, phrase_field(f'GO LIVE {app["project"]}', 'go live') + button('Go live'), back, 'stack'))
                      + '</section>')
    return ''.join(blocks)


def management(data, token, back):
    app = data['app']
    instance = {'instance': app['id']}
    blocks = []
    if data['secrets']:
        rows = ''.join(field(f'{item["label"]}{" (required)" if item["required"] else ""}', f'secret.{item["name"]}', '', 'password',
                             hint=('Set. Enter a new value to replace it.' if item['set'] else 'Not set'), ident=True, attrs='autocomplete="off"')
                       for item in data['secrets'])
        heading, explain = (('Runtime variables', 'Values are sent encrypted to the server, the app restarts, and they are never shown '
                             'again. Values the browser needs, such as NEXT_PUBLIC_ settings, are set in the Mac Studio build.')
                            if data.get('repository') else
                            ('Settings and secrets', 'Values are sent encrypted to the server and never shown again.'))
        blocks.append(f'<section class="band" id="settings"><h2>{heading}</h2><p>{esc(explain)}</p>'
                      + form('app-secrets', token, instance, rows + f'<div class="actions">{button("Save and restart", "secondary")}</div>', back, 'stack')
                      + '</section>')
    newer = [item['version'] for item in data['versions'] if item['version'] != app['version']]
    changes = ''
    if newer and app['status'] in ('active', 'staged'):
        changes += form('app-update', token, instance, '<label class="sr-only" for="version-choice">Version</label>'
                        '<select id="version-choice" name="version">' + ''.join(f'<option value="{esc(item)}">{esc(item)}</option>' for item in newer)
                        + '</select>' + button('Update version', 'secondary'), back, 'inline-form')
    if any(item['kind'] == 'update' and item['status'] == 'succeeded' for item in data['deployments']) and app['status'] in ('active', 'staged'):
        changes += ('<details><summary>Roll back the last update</summary>'
                    + form('app-rollback', token, instance, phrase_field(f'ROLL BACK {app["project"]}', 'roll back') + button('Roll back', 'secondary'),
                           back, 'stack') + '</details>')
    if changes:
        explain = ('Rolling back runs the release this application ran before the last update. This application keeps no data.'
                   if data.get('repository') else
                   'Deploy saves a backup first. Rolling back restores the previous version, not the data. '
                   'To bring the data back, restore that backup from Backups.')
        title = 'Rollback' if data.get('repository') else f'Version {esc(app["version"])}'
        blocks.append(f'<section class="band"><h2>{title}</h2><p>{explain}</p>{changes}</section>')
    actions = []
    if app['status'] in ('active', 'staged'):
        if data.get('repository'):
            if data.get('credential_available'):
                actions.append(form('reveal', token, instance, button('View staging credentials', 'secondary'), back))
        else:
            actions.append(form('app-health', token, instance, button('Check health', 'quiet'), back))
            actions.append(form('remote-logs', token, {'server': app['server'], 'project': app['project']}, button('Recent logs', 'quiet'), back))
    if app['status'] == 'archived':
        actions.append(form('app-unarchive', token, instance, button('Unarchive', 'secondary'), back))
    clone = ''
    if app['kind'] != 'development':
        clone = ('<details><summary>Make a development copy</summary><p>Restores the latest recovery point into a new development '
                 'application on the same server. Production secrets are not copied and outbound email is off.</p>'
                 + form('app-clone', token, instance, field('Short name', 'slug', ident=True, hint='For example northwind-test')
                        + button('Make a copy', 'secondary'), back, 'stack') + '</details>')
    archive = ''
    if app['status'] in ('active', 'staged', 'suspended'):
        archive = ('<details><summary>Archive</summary><p>Stops the application and shows a paused notice. Data, volumes and backups are kept; '
                   'unarchive to bring it back.</p>' + form('app-archive', token, instance, phrase_field(f'ARCHIVE {app["project"]}', 'archive')
                                                             + button('Archive', 'secondary'), back, 'stack') + '</details>')
    blocks.append(f'<section class="band"><h2>Manage</h2><div class="actions">{"".join(actions)}</div>{clone}{archive}</section>')
    return ''.join(blocks)


# Settings: packages from GitHub and DNS zones ------------------------------------------------------------------

def sources_settings(data, token, operator):
    rows = ''.join(f'<li><div><strong>{esc(item["owner"])}/{esc(item["repo"])}</strong><span class="muted">{esc(item["detail"])} · '
                   f'{esc(item["ref"])} at {esc(item["revision"][:12])} · checked {esc(when(item["checked"]))}</span></div>'
                   + (form('source-refresh', token, {'source': item['id']}, button('Check for a new version', 'quiet'), '/settings') if operator else '')
                   + '</li>' for item in data.get('sources', []))
    connect = ''
    if operator:
        connect = ('<details><summary>Connect a repository</summary>'
                   + form('source-connect', token, {}, '<div class="grid-2">' + field('Owner', 'owner', ident=True, required=True, hint='For example kingnazz')
                          + field('Repository', 'repo', ident=True, required=True, hint='For example vlyntro-crm') + '</div>'
                          + '<div class="grid-2">' + field('Branch or tag', 'ref', 'main', ident=True)
                          + field('Package file', 'path', 'vlyntro-package.json', ident=True) + '</div>'
                          + field('GitHub token', 'token', kind='password', ident=True, attrs='autocomplete="off"',
                                  hint='Only for private repositories: a fine-grained token with read access to contents')
                          + f'<div class="actions">{button("Connect", "secondary")}</div>', '/settings', 'stack') + '</details>')
    return (f'<section class="band" id="packages"><h2>Packages from GitHub</h2><p>The repository’s CI builds the images and publishes '
            f'vlyntro-package.json with their digests. Deploy reads it at a commit and never builds on a server.</p>'
            f'{f"<ul class=plain-list>{rows}</ul>" if rows else ""}{connect}</section>')


def zones_settings(data, token, operator):
    rows = ''.join(f'<li><span>{esc(item["zone"])}</span>{status("online", "Connected")}</li>' for item in data.get('zones', []))
    connect = ''
    if operator:
        connect = ('<details><summary>Connect a Cloudflare zone</summary>'
                   + form('zone-connect', token, {}, field('Domain', 'zone', ident=True, required=True, hint='For example vlyntro.com')
                          + field('Cloudflare API token', 'token', kind='password', ident=True, required=True, attrs='autocomplete="off"',
                                  hint='Limited to this zone with DNS edit permission. Stored encrypted.')
                          + f'<div class="actions">{button("Connect", "secondary")}</div>', '/settings', 'stack') + '</details>')
    return (f'<section class="band" id="dns"><h2>DNS</h2><p>Deploy creates records for new applications in connected zones. It never '
            f'changes or deletes an existing record.</p>{f"<ul class=plain-list>{rows}</ul>" if rows else ""}{connect}</section>')


def deployments(data, ops):
    """Every application change, newest first, in plain words; server set-ups follow."""
    rows = ''.join(f'<tr><td>{esc(when(item["created"]))}</td><th scope="row"><a class="text-link" href="/applications/{esc(item["instance"])}">'
                   f'{esc(item["company"])}</a></th><td>{esc(HISTORY_WORDS.get(item["kind"], item["kind"]))}</td>'
                   f'<td>{status(STEP_TONES.get(item["status"], item["status"]), item["status"].capitalize())}</td>'
                   f'<td>{esc(item["detail"])}</td><td>{esc(item["server_label"])}</td></tr>' for item in data.get('recent', []))
    setups = ''.join(f'<li><span>{esc(job["project"])} set up</span><span class="muted">{esc(when(job["updated"]))}</span></li>'
                     for job in ops.get('jobs', []) if job['action'] == 'bootstrap' and job['status'] == 'succeeded')
    table = (f'<div class="scroll"><table><thead><tr><th scope="col">When</th><th scope="col">Application</th><th scope="col">Change</th>'
             f'<th scope="col">Result</th><th scope="col">Detail</th><th scope="col">Server</th></tr></thead><tbody>{rows}</tbody></table></div>'
             if rows else empty('No deployments yet', 'Deployments, updates, rollbacks and setting changes appear here.',
                                '<a class="button button-primary" href="/applications/new">Deploy an application</a>'))
    return ('<section class="hero"><h1>Deployments</h1><p class="lede">Every installation, update, rollback and settings change, newest first.</p></section>'
            + table + (f'<section class="band"><h2>Servers set up</h2><ul class="activity">{setups}</ul></section>' if setups else ''))
