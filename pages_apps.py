"""Applications: the list, the deployment wizard and the management page. Server-rendered, no JavaScript."""
import re
import urllib.parse
from charts import esc
import charts
import pages_releases
from pages import (APP_TABS, RANGE_SECONDS, button, check, empty, field, form, menu_link, phrase_field, pick, radios, range_picker,
                   row_menu, select, status, tab_bar, uptime_panel, when)

CATEGORY = {'crm': 'CRM', 'website': 'Website', 'app': 'Application'}
ENVIRONMENT = {'production': 'Production', 'demo': 'Demo', 'development': 'Development'}
KIND_WORDS = {'production': 'Production', 'demo': 'Demo', 'development': 'Development'}
STEP_LABELS = {'provision': 'Install', 'dns': 'Domain', 'https': 'HTTPS and health', 'backups': 'Backups', 'run': 'Run'}
HISTORY_WORDS = {'deploy': 'Deployed', 'update': 'Updated', 'rollback': 'Rolled back', 'configure': 'Settings changed',
                 'archive': 'Archived', 'unarchive': 'Unarchived', 'health': 'Health check', 'pause': 'Paused', 'resume': 'Resumed',
                 'go-live': 'Went live', 'delete': 'Deleted'}
STEP_TONES = {'done': 'done', 'running': 'in progress', 'pending': 'pending', 'failed': 'failed', 'skipped': 'skipped'}


def domain(app):
    hosts = list(app.get('hostnames', {}).values())
    return hosts[0] if hosts else ''


def health_word(value):
    return {'healthy': status('healthy', 'Healthy'), 'unhealthy': status('unhealthy', 'Unhealthy')}.get(value, '')


def app_list(data, operator, other=''):
    apps = data.get('apps', [])
    labels = data.get('servers', {})
    action = ('<div class="actions">' + ('<a class="button button-primary" href="/applications/new">Deploy an application</a>' if operator else '')
              + '<a class="button button-secondary" href="/applications/github">GitHub repositories</a></div>')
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

def repository_fields(token, values):
    """The owner/repository form, for repositories the connected GitHub App does not list."""
    fields = ('<div class="grid-2">'
              + field('GitHub owner', 'owner', values.get('owner', ''), required=True, ident=True, attrs='maxlength="39"')
              + field('Repository', 'repo', values.get('repo', ''), required=True, ident=True, attrs='maxlength="100"')
              + field('Branch', 'branch', values.get('branch', 'main'), required=True, ident=True, attrs='maxlength="100"')
              + field('Application directory', 'root', values.get('root', ''), ident=True,
                      hint='Leave empty for the repository root.', attrs='maxlength="160"')
              + '</div>'
              + field('GitHub read token', 'token', '', 'password', hint='Only for private repositories outside the connected GitHub account.',
                      attrs='autocomplete="off"')
              + f'<div class="actions">{button("Review release")}</div>')
    return form('repository-review', token, {}, fields, '/applications/new?source=github', 'stack')


def repository_form(token, values):
    return ('<section class="hero"><p class="crumb"><a href="/applications/new">Deploy an application</a></p>'
            '<h1>Deploy from GitHub</h1><p class="lede">Review a Next.js app, Node.js server or static Vite release built by your approved Mac Studio workflow.</p></section>'
            f'<section class="panel">{repository_fields(token, values)}</section>')


READY_STATES = ('current', 'administrator')


def repository_picker(data, token):
    """Deploy from GitHub with the App connected: choose a repository from the list instead of typing it."""
    rows = [repo for repo in data.get('repositories', []) if repo['present'] and not repo['fork'] and not repo['archived']]
    ready = [repo for repo in rows if repo['state'] in READY_STATES]
    others = [repo for repo in rows if repo['state'] not in READY_STATES]

    def options(items, word):
        return ''.join(f'<option value="{int(repo["id"])}">{esc(repo["name"])} · {word}</option>' for repo in items)
    groups = ((f'<optgroup label="Approved">{options(ready, "approved")}</optgroup>' if ready else '')
              + (f'<optgroup label="Set up first">{options(others, "set up")}</optgroup>' if others else ''))
    picker = ('<form class="stack" method="get" action="/applications/github/open">'
              '<div class="field"><label class="field-label" for="pick-repository">Repository</label>'
              f'<select id="pick-repository" name="repository" required>{groups}</select></div>'
              f'<div class="actions">{button("Continue")}</div></form>') if rows else empty(
                  'No repositories yet', 'The GitHub App lists none. Check its repository access on GitHub.')
    hint = ('<p class="muted">An approved repository opens with a Deploy button. Any other opens with what it still needs, '
            'and the files to add on GitHub in one click each.</p>')
    return ('<section class="hero"><p class="crumb"><a href="/applications/new">Deploy an application</a></p>'
            '<h1>Deploy from GitHub</h1><p class="lede">Choose a repository from your connected GitHub account.</p></section>'
            f'<section class="panel">{picker}{hint if rows else ""}</section>'
            '<details class="band"><summary>A repository the GitHub App does not list</summary>'
            f'{repository_fields(token, {})}</details>')


# GitHub's new-file page accepts a file name and its contents in the link. Beyond about 6 KB GitHub refuses the link.
GITHUB_LINK_LIMIT = 6000
LINK_SAFE = "/:@,.-_~$'(){}[]*!"


def github_new_file(repository, branch, path, text):
    """A link to GitHub's new-file page with the file filled in, or None when it would be too long for GitHub."""
    url = (f'https://github.com/{repository}/new/{urllib.parse.quote(branch, safe="/")}'
           f'?filename={urllib.parse.quote_plus(path, safe=LINK_SAFE)}&value={urllib.parse.quote_plus(text, safe=LINK_SAFE)}')
    return url if len(url) <= GITHUB_LINK_LIMIT else None


def github_add_files(data):
    """One-click links that open GitHub with each release file filled in. Committing stays on GitHub, under your account."""
    kit, repo = data.get('kit'), data['repository']
    committed = (data.get('scan') or {}).get('workflow') in ('template', 'custom') or data.get('trusted')
    if not kit or committed:
        return ''
    base = f'/applications/github/{int(repo["id"])}/workflow'
    workflow = github_new_file(repo['name'], kit['branch'], kit['path'], kit['workflow'])
    main = (f'<a class="button button-primary" href="{esc(workflow)}" rel="noopener">Add the workflow on GitHub</a>' if workflow else
            f'<a class="button button-primary" href="{base}">Copy the workflow</a>')
    extra = []
    for path, text in kit['files']:
        link = github_new_file(repo['name'], kit['branch'], path, text)
        extra.append(f'<li><a class="text-link" href="{esc(link)}" rel="noopener"><code translate="no">{esc(path)}</code></a></li>' if link else
                     f'<li><code translate="no">{esc(path)}</code> (copy it from <a class="text-link" href="{base}">Release workflow</a>)</li>')
    framework = FRAMEWORK_LABELS.get(kit['framework'], kit['framework'])
    builder = ('<p>The Mac Studio builder for this repository is ready.</p>' if kit['listed'] else
               '<p><strong>Builder:</strong> this repository also needs its own Mac Studio builder, set up once. '
               f'<a class="text-link" href="{base}">See how</a>.</p>')
    return ('<section class="band" id="add-files"><h2>Add the files on GitHub</h2>'
            f'<p>Each link opens GitHub with the file filled in, for a {esc(framework)} app on {esc(kit["branch"])}. '
            'Select <strong>Commit changes</strong> there, then come back. Keep the workflow exactly as generated and approving it '
            'takes one click.</p>'
            f'<div class="actions">{main}</div>'
            '<p class="muted">Also add these if the repository does not have them yet:</p>'
            f'<ul class="github-needs">{"".join(extra)}</ul>{builder}</section>')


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
    suggested = re.sub(r'[^a-z0-9]+', '-', data['repository'].split('/')[-1].lower()).strip('-')[:30].strip('-')
    fields = (
        '<div class="grid-2">'
        + field('Application name', 'slug', values.get('slug', suggested), required=True, ident=True, attrs='maxlength="30"',
                hint='Lowercase letters, digits and hyphens. Part of the staging address.')
        + select('Staging server', 'server', [('', 'Choose a server')] + servers,
                 values.get('server', servers[0][0] if len(servers) == 1 else ''), required=True)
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
            f'{review_data(data.get("data") or {})}'
            f'<dt>Build</dt><dd><a class="text-link" href="{link}">Successful Mac Studio run</a></dd></dl>{fields}</section>')


def review_data(shape):
    """What vlyntro.json at the reviewed commit adds: the data it keeps and the migration it runs."""
    rows = f'<dt>Data</dt><dd>{esc(pages_releases.data_words(shape))}</dd>'
    if shape.get('migrate'):
        rows += f'<dt>Migration</dt><dd><code translate="no">{esc(shape["migrate"])}</code></dd>'
    if shape.get('worker'):
        rows += f'<dt>Worker</dt><dd><code translate="no">{esc(shape["worker"])}</code></dd>'
    return rows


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
    if operator and app['status'] in ('active', 'staged') and not (data.get('release_state') or {}).get('production'):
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


def delete_section(data, token):
    """Delete for good, typed. Production also needs a backup from the last 24 hours, checked by the controller."""
    app = data['app']
    if app['status'] in ('deleted', 'retired', 'replaced'):
        return ''
    if not data.get('deletable'):
        return ('<details><summary>Delete</summary><p class="muted">This server’s agent policy does not allow deleting '
                'applications. Add <code>teardown</code> to its package actions on the server, or archive the application.</p></details>')
    backup = (' Production needs a backup from the last 24 hours first.' if app['kind'] == 'production' else '')
    return ('<details><summary>Delete</summary><p>Removes the application from its server for good: containers, database and '
            'file volumes, its route and its files. Backups are kept and expire under their usual retention, so it can still be '
            f'restored. DNS records Deploy created stay until you remove them in Cloudflare.{backup}</p>'
            + form('app-delete', token, {'instance': app['id']}, phrase_field(f'DELETE {app["project"]}', 'delete')
                   + button('Delete application', 'danger'), '/applications', 'stack') + '</details>')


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
             ('Version', f'<code translate="no" title="{esc(app["version"])}">{esc(app["version"][:12])}</code>'
              if re.fullmatch(r'[0-9a-f]{40}', app['version'] or '') else esc(app['version'])),
             ('Server', f'<a class="text-link" href="/servers/{esc(app["server"])}">{esc(data.get("server_label", app["server"]))}</a>'),
             ('Database', esc('PostgreSQL' if data.get('database') else 'None')),
             ('Backups', esc(f'Every {data["backups"]["every"] // 3600} h, last {when(data["backups"]["latest"])}') if data['backups']['every']
              else status('unprotected', 'Off') if app['kind'] == 'production' else 'Off')]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    launch, controls = '', ''
    if operator and app['status'] in ('active', 'staged', 'suspended', 'archived'):
        launch = go_live(data, token, back)
        controls = management(data, token, f'{base}/settings' if tab else back)
    elif operator and app['status'] in ('failed', 'waiting for server'):
        # A deployment that never came up: nothing to manage, but it can still be cleaned up.
        controls = f'<section class="band"><h2>Manage</h2>{delete_section(data, token)}</section>'
    if tab == 'settings' and not controls:
        controls = empty('Nothing to change here', 'Operators can change settings, versions and the application’s state.')
    history = ''.join(f'<tr><td>{esc(when(item["created"]))}</td><th scope="row">{esc(HISTORY_WORDS.get(item["kind"], item["kind"]))}</th>'
                      f'<td>{status(STEP_TONES.get(item["status"], item["status"]), item["status"].capitalize())}</td><td>{esc(item["detail"])}</td><td>{esc(item.get("actor", ""))}</td></tr>'
                      for item in data['deployments'])
    usage = data.get('usage')
    sections = [('overview', progress), ('overview', f'<dl class="facts facts-band">{dl}</dl>'),
                ('overview', uptime_panel((usage or {}).get('uptime'), name, 'running')), ('metrics', usage_section(usage, tab)),
                ('overview', release_section(data, token, operator) if data.get('repository') else ''),
                ('overview', pages_releases.release_actions(data, token, operator)), ('overview', domains_section(data)),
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
    shape = data.get('data') or {}
    if changes:
        explain = (('Rolling back runs the release this application ran before the last update. ' +
                    ('Its database keeps the current schema and data: an older image does not undo a migration.'
                     if shape.get('database') else 'Data volumes are kept.' if shape.get('volumes') else 'This application keeps no data.'))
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
            if (data.get('release_state') or {}).get('production'):
                actions.append(form('app-health', token, instance, button('Check health', 'quiet'), back))
            shape = data.get('data') or {}
            target = {'server': app['server'], 'project': app['project']}
            if shape.get('worker') or shape.get('database'):
                # Each process's own lines: the web service, the background worker and the database.
                for service, label in (('web', 'Web logs'), ('worker', 'Worker logs'), ('db', 'Database logs')):
                    if service == 'web' or (service == 'worker' and shape.get('worker')) or (service == 'db' and shape.get('database')):
                        actions.append(form('remote-logs', token, {**target, 'service': service}, button(label, 'quiet'), back))
            else:
                actions.append(form('remote-logs', token, target, button('Recent logs', 'quiet'), back))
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
    delete = delete_section(data, token)
    blocks.append(data_section(data, token, back))
    blocks.append(f'<section class="band"><h2>Manage</h2><div class="actions">{"".join(actions)}</div>{clone}{archive}{delete}</section>')
    return ''.join(blocks)


def data_section(data, token, back):
    """What a repository application keeps: its database, data volumes and worker, and the database credentials."""
    shape, app = data.get('data') or {}, data['app']
    if not shape.get('stateful'):
        return ''
    facts = [('Database', esc(shape['database'] or 'None'))]
    if shape.get('migrate'):
        facts.append(('Migration', f'<code translate="no">{esc(shape["migrate"])}</code>'))
    if shape.get('worker'):
        facts.append(('Worker', f'<code translate="no">{esc(shape["worker"])}</code>'))
    if shape.get('volumes'):
        facts.append(('Data volumes', ', '.join(f'<code translate="no">{esc(name)}</code> at <code translate="no">{esc(path)}</code>'
                                                for name, path in sorted(shape['volumes'].items()))))
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    rotate = ''
    if shape.get('database') and app['status'] in ('active', 'staged'):
        rotate = ('<details><summary>Rotate the database credentials</summary><p>A recovery point is taken, the database user gets a '
                  'new password and the application restarts with the new DATABASE_URL. If it does not come back, the previous '
                  'password is put back.</p>' + form('app-db-rotate', token, {'instance': app['id']},
                                                     phrase_field(f'ROTATE {app["project"]}', 'rotate')
                                                     + button('Rotate credentials', 'secondary'), back, 'stack') + '</details>')
    return (f'<section class="band" id="data"><h2>Data</h2><p>The database and data volumes are never removed by an update, a '
            f'rollback or archiving; they are backed up with the application and restored from the Backups page.</p>'
            f'<dl class="facts">{dl}</dl>{rotate}</section>')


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


# Connect GitHub -------------------------------------------------------------------------------------------------

GITHUB_STATES = {'current': ('online', 'Approved'), 'changed': ('needs review', 'Workflow changed'),
                 'missing': ('failed', 'Workflow not found'), 'unknown': ('pending', 'Approved, not checked'),
                 'administrator': ('protected', 'Set by administrator'), 'listed': ('pending', 'Not approved'),
                 'fork': ('skipped', 'Fork'), 'archived': ('retired', 'Archived'), 'removed': ('expired', 'Not in the installation')}
RELEASE_WORKFLOW = '.github/workflows/vlyntro-release.yml'


def github_state(state):
    word, label = GITHUB_STATES.get(state, ('pending', state))
    return status(word, label)


def github_synced(connection):
    if not connection['synced']:
        return 'Not listed yet'
    return f'Listed {when(connection["synced"])}'


def github_list(data, token, operator):
    """Every repository the connected installation lists, and whether it may deploy."""
    connection = data.get('connection')
    intro = ('<section class="hero"><p class="crumb"><a href="/applications">Applications</a></p><h1>GitHub repositories</h1>'
             '<p class="lede">Repositories your GitHub App lists. A repository deploys only after an operator approves its release workflow.</p>')
    if not connection:
        action = '<a class="button button-primary" href="/settings#github">Connect GitHub</a>' if operator else ''
        return intro + '</section>' + empty('GitHub is not connected', 'Connect your GitHub account in Settings. New repositories '
                                            'then appear here on their own.', action)
    refresh = (form('github-refresh', token, {}, button('Refresh now', 'secondary'), '/applications/github')
               if operator else '')
    note = f'<p class="muted">{esc(connection["detail"])}</p>' if connection.get('detail') else ''
    head = (intro + f'<p class="muted">{esc(connection["account"])} · '
            f'{"All repositories" if connection["selection"] == "all" else "Selected repositories"} · {esc(github_synced(connection))}, '
            f'then every {data["every"] // 60} minutes</p><div class="actions">{refresh}</div>{note}</section>')
    rows = ''.join(
        f'<tr><th scope="row"><a class="app-name" href="/applications/github/{int(repo["id"])}"><strong translate="no">{esc(repo["name"])}</strong>'
        f'<span>{"Private" if repo["private"] else "Public"}{" · fork" if repo["fork"] else ""}</span></a></th>'
        f'<td>{github_state(repo["state"])}</td><td>{"—" if repo["fork"] or repo["archived"] else esc(github_detected(repo.get("scan") or {}))}</td>'
        f'<td class="cell-mono">{esc(repo["branch"] or "—")}</td>'
        f'<td>{esc(when(repo["pushed"]) if repo["pushed"] else "—")}</td></tr>' for repo in data.get('repositories', []))
    listing = (f'<div class="table-card"><table class="resources"><thead><tr><th scope="col">Repository</th><th scope="col">Deployment</th>'
               f'<th scope="col">Detected</th><th scope="col">Default branch</th><th scope="col">Last push</th></tr></thead>'
               f'<tbody>{rows}</tbody></table></div>'
               if rows else empty('No repositories yet', 'The installation lists none. Check the App’s repository access on GitHub.'))
    return head + listing


def github_detected(scan):
    if not scan:
        return 'Not checked yet'
    if scan.get('error'):
        return 'Could not check'
    return scan.get('label', 'Not recognised') + ('' if scan.get('supported') else ' (not supported yet)')


def github_checklist(checks):
    items = ''.join(f'<li><div><span>{esc(item["label"])}</span>'
                    + (f'<span class="hint">{esc(item["hint"])}</span>' if item['hint'] else '') + '</div>'
                    + (status('done', 'Done') if item['ok'] else status('pending', 'Not yet')) + '</li>' for item in checks)
    return f'<ul class="plain-list github-checks">{items}</ul>'


def github_scan(data, token, operator, base):
    """How the repository builds, from plain detection, plus the optional AI suggestion."""
    scan, ident = data['scan'], int(data['repository']['id'])
    again = (form('github-scan', token, {'repository': ident}, button('Check again', 'secondary'), base)
             if operator and data['repository']['present'] and data['connected'] else '')
    if not scan:
        body = '<p class="muted">Not checked yet. Deploy checks new repositories after each listing.</p>'
    elif scan.get('error'):
        body = f'<p>Could not check: {esc(scan["error"])}</p>'
    else:
        facts = [('Detected', esc(scan['label']) + ('' if scan['supported'] else ' <span class="muted">(Deploy cannot build this yet)</span>')),
                 ('Package manager', esc(scan.get('package_manager') or '—')), ('Build', code_or_dash(scan.get('build'))),
                 ('Start', code_or_dash(scan.get('start'))), ('Port', esc(str(scan['port'])) if scan.get('port') else '—'),
                 ('Runtime', esc(scan.get('runtime') or '—')),
                 ('Runtime settings', esc(', '.join(scan.get('env') or [])) or '—'),
                 ('Built in at build time', esc(', '.join(scan.get('build_env') or [])) or '—'),
                 ('Data', esc(pages_releases.data_words({**scan['data'], 'stateful': True}) if scan.get('data') else
                              f'Uses {scan["database"]}, not declared' if scan.get('database') else 'None declared')),
                 ('At commit', f'<code translate="no">{esc(scan.get("commit", "")[:12])}</code>')]
        missing = ''.join(f'<li>{esc(item)}</li>' for item in scan.get('missing') or [])
        notes = ''.join(f'<li>{esc(item)}</li>' for item in scan.get('notes') or [])
        body = ('<dl class="release-review">' + ''.join(f'<dt>{label}</dt><dd>{value}</dd>' for label, value in facts) + '</dl>'
                + (f'<h3>Still missing</h3><ul class="github-needs">{missing}</ul>' if missing else '')
                + (f'<ul class="github-needs muted">{notes}</ul>' if notes else ''))
    unsure = bool(scan) and (scan.get('error') or not scan.get('sure'))
    ai = scan.get('ai') if scan else None
    suggestion = ''
    if ai:
        suggestion = ('<h3>AI suggestion</h3>'
                      f'<p>{esc(ai["summary"])}</p><dl class="release-review">'
                      f'<dt>Proposed</dt><dd>{esc(FRAMEWORK_LABELS.get(ai["framework"], ai["framework"].capitalize()))}'
                      f', {esc(ai["confidence"])} confidence</dd>'
                      f'<dt>App folder</dt><dd>{code_or_dash(ai["root"]) if ai["root"] else "Repository root"}</dd>'
                      f'<dt>Build</dt><dd>{code_or_dash(ai["build"])}</dd><dt>Start</dt><dd>{code_or_dash(ai["start"])}</dd>'
                      f'<dt>Port</dt><dd>{esc(str(ai["port"])) if ai["port"] else "—"}</dd>'
                      f'<dt>Runtime settings</dt><dd>{esc(", ".join(ai["env"])) or "—"}</dd></dl>'
                      + (f'<h3>Proposed changes</h3><ol class="github-needs">{"".join(f"<li>{esc(item)}</li>" for item in ai["changes"])}</ol>'
                         if ai['changes'] else '')
                      + f'<p class="muted">{esc(ai["model"])} at commit <code translate="no">{esc(ai["commit"][:12])}</code>, '
                      f'{esc(when(ai["at"]))}{" by " + esc(ai["actor"]) if ai["actor"] else ""}: {int(ai["input"]):,} tokens in, '
                      f'{int(ai["output"]):,} out, about ${float(ai["cost"]):.4f}. A proposal only: it changes nothing, and the '
                      f'runner, image and approval stay yours.</p>')
    ask = ''
    if operator and unsure and data['repository']['present'] and data['connected']:
        if data['ai_ready']:
            ask = ('<p class="muted">Detection is unsure. Claude Haiku 5.5 can read the same files (never .env values) and '
                   'propose a plan, for about $0.002. The files are sent to Anthropic.</p>'
                   + form('github-suggest', token, {'repository': ident}, button('Ask again' if ai else 'Suggest with AI', 'secondary'), base))
        else:
            ask = ('<p class="muted">Detection is unsure. To get an AI suggestion, add an Anthropic API key in '
                   '<a class="text-link" href="/settings#github-ai">Settings</a>.</p>')
    return (f'<section class="band" id="builds"><h2>How it builds</h2>{body}{suggestion}{ask}'
            + (f'<div class="actions">{again}<a class="button button-quiet" href="{base}/workflow">Release workflow</a></div>'
               if again or data['repository']['present'] else '') + '</section>')


def code_or_dash(value):
    return f'<code translate="no">{esc(value)}</code>' if value else '—'


def github_repository(data, token, operator):
    repo, trusted, approval = data['repository'], data.get('trusted'), data.get('approval')
    name, ident = repo['name'], int(repo['id'])
    base = f'/applications/github/{ident}'
    facts = [('Deployment', github_state(data['state'])), ('Visibility', 'Private' if repo['private'] else 'Public'),
             ('Default branch', esc(repo['branch'] or '—')), ('Last push', esc(when(repo['pushed']) if repo['pushed'] else '—'))]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    sections = [f'<dl class="facts facts-band">{dl}</dl>']
    if trusted:
        by = (f'<dt>Approved</dt><dd>{esc(when(approval["created"]))}{" by " + esc(approval["actor"]) if approval["actor"] else ""}, '
              f'at commit <code translate="no">{esc(approval["revision"][:12])}</code></dd>') if approval and not data['administered'] else (
              '<dt>Approved</dt><dd>By an administrator, in the controller environment</dd>')
        sections.append(
            f'<section class="band"><h2>Trusted build</h2><dl class="release-review">{by}'
            f'<dt>Branch</dt><dd>{esc(trusted["branch"])}</dd>'
            f'<dt>Workflow</dt><dd><code translate="no">{esc(trusted["workflow"])}</code></dd>'
            f'<dt>Workflow blob</dt><dd><code translate="no">{esc(trusted["blob"])}</code></dd>'
            f'<dt>Job</dt><dd>{esc(trusted["job"])}</dd>'
            f'<dt>Runner</dt><dd><code translate="no">{esc(trusted["runner"])}</code>, label <code translate="no">{esc(trusted["label"])}</code></dd>'
            f'<dt>Image</dt><dd><code translate="no">{esc(trusted["image"])}</code></dd>'
            f'<dt>Framework</dt><dd>{esc(FRAMEWORK_LABELS.get(trusted["framework"], trusted["framework"]))}</dd></dl></section>')
    deploy = ''
    if trusted and operator and data['ready']:
        owner, repository = name.split('/')
        deploy = form('repository-review', token, {'owner': owner, 'repo': repository, 'branch': trusted['branch'], 'root': ''},
                      f'<div class="actions">{button("Deploy")}</div>', base)
    sections.append(f'<section class="band" id="steps"><h2>{"Ready to deploy" if data["ready"] else "Steps to deploy"}</h2>'
                    f'{github_checklist(data["checks"])}{deploy}'
                    '<p class="muted">Deployment goes to staging servers. Keep branch protection on the release branch, so only '
                    'you push the commits the trusted workflow builds.</p></section>')
    sections.append(github_add_files(data))
    sections.append(github_scan(data, token, operator, base))
    if operator and not data['administered'] and repo['present'] and not repo['fork'] and not repo['archived'] and data['connected']:
        label = 'Review the new version' if data['state'] in ('changed', 'missing') else 'Approve again' if approval else 'Approve for deployment'
        template = (data.get('scan') or {}).get('workflow') == 'template'
        start = form('github-inspect', token, {'repository': ident, **({'workflow': RELEASE_WORKFLOW} if template else {})},
                     '<p>Deploy reads the branch’s current commit and lists its workflow files. Nothing is approved until you '
                     'read the workflow and confirm.</p>'
                     + field('Release branch', 'branch', (trusted or {}).get('branch') or repo['branch'] or 'main', required=True, ident=True,
                             attrs='maxlength="100"')
                     + f'<div class="actions">{button("Read the workflow" if template else "Choose the workflow", "primary" if not approval else "secondary")}</div>',
                     base, 'stack')
        sections.append(f'<section class="band" id="approve"><h2>{esc(label)}</h2>{start}</section>')
    if operator and approval and not data['administered']:
        sections.append('<details class="band"><summary>Revoke approval</summary><p>Running applications keep running. New reviews and '
                        'pending updates are refused.</p>'
                        + form('github-revoke', token, {'repository': ident}, phrase_field(f'REVOKE {approval["repository"]}', 'revoke')
                               + f'<div class="actions">{button("Revoke approval", "danger")}</div>', base, 'stack') + '</details>')
    return (f'<section class="hero"><p class="crumb"><a href="/applications/github">GitHub repositories</a></p>'
            f'<h1 translate="no">{esc(name)}</h1><p class="lede"><a class="text-link" href="https://github.com/{esc(name)}" rel="noopener">'
            f'Open on GitHub</a></p></section>' + ''.join(sections))


# The labels of repositories.FRAMEWORKS; a test keeps them in step.
FRAMEWORK_LABELS = {'nextjs': 'Next.js', 'node': 'Node.js server', 'static': 'Static site (Vite)'}


def github_draft(data, token, values):
    """Step 2 of an approval: choose the workflow, then read it and pin the builder."""
    ident = int(data['repository_id'])
    back = f'/applications/approve/{data["draft"]}'
    hero = (f'<section class="hero"><p class="crumb"><a href="/applications/github/{ident}">{esc(data["name"])}</a></p>'
            f'<h1>Approve for deployment</h1><p class="lede"><span translate="no">{esc(data["name"])}</span> on {esc(data["branch"])} at '
            f'<code translate="no">{esc(data["commit"][:12])}</code></p></section>')
    if not data.get('workflow'):
        first = RELEASE_WORKFLOW if RELEASE_WORKFLOW in data['workflows'] else data['workflows'][0]
        choices = radios('Release workflow', 'workflow', [(path, path, '') for path in data['workflows']], first)
        return hero + ('<section class="panel">' + form('github-inspect', token, {'repository': ident, 'branch': data['branch']},
                                                         choices + f'<div class="actions">{button("Read this workflow")}</div>',
                                                         back, 'stack') + '</section>')
    runners = [(f'{item["runner"]}/{item["label"]}', f'{item["runner"]} ({item["label"]})') for item in data['runners']]
    current = data.get('current') or {}
    chosen = values.get('runner') or (f'{current["runner"]}/{current["label"]}' if current else
                                      runners[0][0] if len(runners) == 1 else '')
    jobs = data.get('jobs') or []
    review = (f'<section class="band"><h2>Read the workflow</h2><p>This exact file, at this commit, is what you approve. Any later change '
              f'to it stops deployments until it is approved again.</p>'
              f'<dl class="release-review"><dt>File</dt><dd><code translate="no">{esc(data["workflow"])}</code></dd>'
              f'<dt>Commit</dt><dd><code translate="no">{esc(data["commit"])}</code></dd>'
              f'<dt>Git blob</dt><dd><code translate="no">{esc(data["blob"])}</code></dd></dl>'
              f'<pre translate="no" tabindex="0" aria-label="Workflow file">{esc(data["text"])}</pre></section>')
    if not runners or not data['prefixes']:
        missing = ' and '.join(item for item, ok in (('VLYNTRO_GITHUB_RUNNERS', runners), ('VLYNTRO_GITHUB_IMAGE_PREFIXES', data['prefixes']))
                               if not ok)
        return hero + review + empty('An administrator needs to list the trusted builders',
                                     f'Set {missing} in the controller environment, then start again. Operators can only '
                                     f'choose runners and image prefixes from those lists.')
    fields = (radios('Framework', 'framework', [(key, label, '') for key, label in data['frameworks']],
                     values.get('framework') or current.get('framework', 'nextjs'))
              + field('Build job', 'job', values.get('job') or current.get('job') or (jobs[0] if jobs else ''), required=True,
                      hint='The job’s name exactly as the workflow names it' + (f'. Found: {", ".join(jobs)}' if jobs else ''),
                      attrs='maxlength="100"')
              + select('Mac Studio runner', 'runner', [('', 'Choose a runner')] + runners, chosen, required=True,
                       hint='From the administrator’s list')
              + field('Image', 'image', values.get('image') or data['image'], required=True, ident=True, attrs='maxlength="200"',
                      hint='Without a tag or digest. Allowed prefixes: ' + ', '.join(data['prefixes']))
              + phrase_field(f'APPROVE {data["repository"]}', 'approve')
              + f'<div class="actions">{button("Approve")}<a class="button button-quiet" href="/applications/github/{ident}">Cancel</a></div>')
    full = form('github-approve', token, {'draft': data['draft']}, fields, back, 'stack')
    template = data.get('template')
    if template:
        quick = (f'<section class="panel"><h2>Matches the Vlyntro template</h2><p>This file is exactly the workflow Deploy '
                 f'generated for this repository, so there is nothing else to review.</p><dl class="release-review">'
                 f'<dt>Framework</dt><dd>{esc(FRAMEWORK_LABELS.get(template["framework"], template["framework"]))}</dd>'
                 f'<dt>Job</dt><dd>{esc(data["job_name"])}</dd>'
                 f'<dt>Runner</dt><dd><code translate="no">{esc(template["runner"])}</code>, label '
                 f'<code translate="no">{esc(template["label"])}</code></dd>'
                 f'<dt>Image</dt><dd><code translate="no">{esc(template["image"])}</code></dd></dl>'
                 + form('github-approve', token, {'draft': data['draft'], 'template': '1'},
                        f'<div class="actions">{button("Approve")}<a class="button button-quiet" href="/applications/github/{ident}">'
                        'Cancel</a></div>', back, 'stack')
                 + f'<details><summary>Use different builder settings</summary>{full}</details></section>')
        return hero + quick + review
    return hero + review + '<section class="panel"><h2>Trusted builder</h2>' + full + '</section>'


def github_settings(data, token, operator):
    connection = data.get('connection')
    lists = (f'<dl class="release-review"><dt>Runners</dt><dd>'
             + (esc(', '.join(f'{item["runner"]} ({item["label"]})' for item in data['runners'])) or 'None listed')
             + '</dd><dt>Image prefixes</dt><dd>' + (esc(', '.join(data['prefixes'])) or 'None listed') + '</dd></dl>'
             '<p class="muted">Set by an administrator as VLYNTRO_GITHUB_RUNNERS and VLYNTRO_GITHUB_IMAGE_PREFIXES in the controller '
             'environment. Approvals can only use these.</p>')
    if connection:
        facts = (f'<dl class="release-review"><dt>Account</dt><dd>{esc(connection["account"])}</dd>'
                 f'<dt>Repositories</dt><dd>{"All repositories" if connection["selection"] == "all" else "Selected repositories"}</dd>'
                 f'<dt>App</dt><dd>{int(connection["app_id"])}, installation {int(connection["installation"])}</dd>'
                 f'<dt>Permissions</dt><dd>{esc(", ".join(f"{name} ({level})" for name, level in connection["permissions"].items()))}</dd>'
                 f'<dt>Listing</dt><dd>{esc(github_synced(connection))}'
                 + (f'. {esc(connection["detail"])}' if connection.get('detail') else '') + '</dd></dl>')
        body = (facts + '<p><a class="text-link" href="/applications/github">GitHub repositories</a></p>'
                + ('<details><summary>Disconnect GitHub</summary><p>Deletes the sealed App key and the repository list. Approvals stay; '
                   'reviews then need a pasted read token. Also delete the key on GitHub.</p>'
                   + form('github-disconnect', token, {}, phrase_field('DISCONNECT GitHub', 'disconnect')
                          + f'<div class="actions">{button("Disconnect", "danger")}</div>', '/settings', 'stack') + '</details>'
                   if operator else ''))
    elif operator and data.get('pending'):
        pending = data['pending']
        body = (f'<p>The App <strong>{esc(pending["name"])}</strong> was created on GitHub for {esc(pending["account"])} '
                f'{esc(when(pending["created"]))}. Install it on your account to finish.</p>'
                f'<div class="actions"><a class="button button-primary" href="https://github.com/apps/{esc(pending["slug"])}/installations/new" '
                'rel="noopener">Install on GitHub</a></div>'
                '<p class="muted">Already installed it? GitHub normally brings you back here on its own. If it did not:</p>'
                + form('github-manifest-finish', token, {}, f'<div class="actions">{button("Finish connecting", "secondary")}</div>',
                       '/settings', 'stack')
                + '<details><summary>Start over</summary><p>Deletes the App’s key from Deploy. Also delete the App on GitHub, under '
                  'Settings → Developer settings → GitHub Apps.</p>'
                + form('github-manifest-cancel', token, {}, f'<div class="actions">{button("Start over", "danger")}</div>',
                       '/settings', 'stack') + '</details>')
    elif operator:
        body = ('<p>Connect your GitHub account in two clicks on GitHub: <strong>Create</strong>, then <strong>Install</strong>. '
                'Deploy asks GitHub for a private App that can only read your repositories and their builds, with no webhook. '
                'GitHub hands its key straight to Deploy, which stores it encrypted.</p>'
                + form('github-manifest-start', token, {},
                       field('App name', 'name', 'Vlyntro Deploy', required=True, ident=True, attrs='maxlength="34"',
                             hint='GitHub App names are unique across GitHub. If GitHub says it is taken, add your account name.')
                       + f'<div class="actions">{button("Connect GitHub")}</div>', '/settings', 'stack')
                + '<details><summary>Use an App you created yourself</summary>'
                '<p>Create a private GitHub App on your account with read-only Metadata, Contents and Actions permissions and no '
                'webhook, install it on All repositories, and paste its ID and private key here. '
                '<a class="text-link" href="https://github.com/settings/apps/new" rel="noopener">New GitHub App</a></p>'
                + form('github-connect', token, {},
                       '<div class="grid-2">' + field('App ID', 'app_id', required=True, ident=True, attrs='inputmode="numeric" maxlength="12"')
                       + field('Account', 'account', ident=True, hint='Only if the App is installed on more than one account',
                               attrs='maxlength="39"') + '</div>'
                       + '<div class="field"><label class="field-label" for="github-key">Private key (.pem)</label>'
                       '<textarea id="github-key" name="private_key" rows="6" required spellcheck="false" autocapitalize="none" '
                       'autocorrect="off" autocomplete="off" aria-describedby="github-key-hint"></textarea>'
                       '<span class="hint" id="github-key-hint">Stored encrypted with the controller’s key, like the Cloudflare token.</span></div>'
                       + f'<div class="actions">{button("Connect GitHub", "secondary")}</div>', '/settings', 'stack')
                + '</details>')
    else:
        body = '<p class="muted">Not connected.</p>'
    ai = data.get('ai')
    if ai:
        ai_body = (f'<p>Saved {esc(when(ai["created"]))}{" by " + esc(ai["actor"]) if ai["actor"] else ""}, sealed like the GitHub key.</p>'
                   + ('<details><summary>Remove the AI key</summary><p>AI suggestions stop. Saved suggestions stay on their '
                      'repositories. Also delete the key in the Anthropic Console.</p>'
                      + form('github-ai-remove', token, {}, phrase_field('REMOVE AI key', 'remove it')
                             + f'<div class="actions">{button("Remove", "danger")}</div>', '/settings', 'stack') + '</details>'
                      if operator else ''))
    elif operator:
        ai_body = form('github-ai-key', token, {},
                       field('Anthropic API key', 'api_key', kind='password', required=True, ident=True,
                             hint='Stored encrypted with the controller’s key. Create one in the Anthropic Console.',
                             attrs='autocomplete="off" maxlength="320"')
                       + f'<div class="actions">{button("Save key", "secondary")}</div>', '/settings', 'stack')
    else:
        ai_body = '<p class="muted">No key saved.</p>'
    ai_section = (f'<h3 id="github-ai">AI suggestions</h3><p>When detection cannot tell how a repository builds, an operator can ask '
                  f'{esc(data.get("model", "Claude Haiku 5.5"))} to read the same files and propose a plan, for about $0.002 a '
                  f'repository. The files are sent to Anthropic. .env values never are. Suggestions never approve or deploy.</p>{ai_body}')
    return (f'<section class="band" id="github"><h2>GitHub</h2><p>New repositories on your account appear under Applications. '
            f'Each deploys only after an operator approves its release workflow.</p>{body}<h3>Trusted builders</h3>{lists}'
            f'{ai_section}</section>')


def github_handoff(data):
    """The step before GitHub: what will happen, and the App manifest the browser posts to GitHub."""
    permissions = ''.join(f'<li>{esc(label)}: read-only</li>' for label in ('Metadata', 'Contents', 'Actions'))
    return (f'<section class="hero"><p class="crumb"><a href="/settings#github">Settings</a></p><h1>Connect GitHub</h1>'
            '<p class="lede">GitHub opens with the App filled in. Check it and select <strong>Create GitHub App</strong>. '
            'GitHub then asks where to install it: choose <strong>All repositories</strong> so new ones appear here on their own, '
            'and select <strong>Install</strong>.</p></section>'
            f'<section class="panel"><h2>{esc(data["name"])}</h2><p>A private App on your account that can:</p><ul>{permissions}</ul>'
            '<p class="muted">It cannot push code, change settings or start builds, and GitHub sends it no events. '
            'You can delete it on GitHub at any time.</p>'
            f'<form class="stack" method="post" action="{esc(data["url"])}">'
            f'<input type="hidden" name="manifest" value="{esc(data["manifest"])}">'
            f'<div class="actions">{button("Continue to GitHub")}'
            '<a class="button button-quiet" href="/settings#github">Cancel</a></div></form></section>')


def github_workflow(data):
    """The ready-to-commit release workflow and files for one repository, and what to tell a coding agent."""
    repo, framework = data['repository'], data['framework']
    base = f'/applications/github/{int(repo["id"])}'
    switch = ' · '.join(
        f'<strong>{esc(label)}</strong>' if key == framework else f'<a class="text-link" href="{base}/workflow?framework={esc(key)}">{esc(label)}</a>'
        for key, label in data['frameworks'])
    blocks = ''.join(f'<h3><code translate="no">{esc(path)}</code></h3><pre translate="no" tabindex="0" aria-label="{esc(path)}">{esc(text)}</pre>'
                     for path, text in [(data['path'], data['workflow'])] + data['files'])
    runner = (f'<p>Runner <code translate="no">{esc(data["label"])}</code> is on the administrator’s list.</p>' if data['listed'] else
              '<p>On the Mac Studio, create this repository’s runner (one VM, its own label):</p>'
              f'<pre translate="no" tabindex="0" aria-label="Mac Studio command">cd ~/Infrastructure/github-actions\n{esc(data["provision"])}</pre>'
              '<p>The release job needs rootless Docker with Buildx and AMD64 emulation on that VM. Then an administrator adds the '
              'runner to <code>VLYNTRO_GITHUB_RUNNERS</code> in the controller environment:</p>'
              f'<pre translate="no" tabindex="0" aria-label="Runner entry">{esc(data["runner_entry"])}</pre>')
    image = ('' if data['image_allowed'] else
             '<p class="muted">No allowed image prefix covers this repository yet. An administrator sets '
             '<code>VLYNTRO_GITHUB_IMAGE_PREFIXES</code>, for example <code>ghcr.io/' + esc(repo['name'].split('/')[0].lower())
             + '/</code>.</p>')
    return (f'<section class="hero"><p class="crumb"><a href="{base}">{esc(repo["name"])}</a></p><h1>Release workflow</h1>'
            f'<p class="lede">Commit these files to <span translate="no">{esc(repo["name"])}</span> on {esc(data["branch"])}. '
            f'If the workflow stays exactly as shown, approving it takes one click.</p><p>{switch}</p></section>'
            '<section class="band"><h2>Tell your coding agent</h2><p>Paste this into Claude, Codex or Antigravity together with the '
            'files below.</p>'
            f'<pre translate="no" tabindex="0" aria-label="Instructions for a coding agent">{esc(data["instructions"])}</pre></section>'
            f'<section class="band"><h2>Mac Studio builder</h2>{runner}{image}</section>'
            f'<section class="band"><h2>Files</h2>{blocks}</section>')
