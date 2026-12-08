"""Phase 7 pages: promote a staged repository release to production, follow it, and roll it back.

The same components, palette and strict CSP as the rest of the console: server-rendered HTML, no scripts. The
preflight is re-run by a plain GET (it changes nothing), and only the typed POST changes anything."""
from charts import esc
from pages import button, empty, field, form, phrase_field, radios, status, when

STATE_WORDS = {'running': ('in progress', 'In progress'), 'active': ('live', 'Live'), 'rolled back': ('rolled back', 'Rolled back'),
               'failed': ('failed', 'Failed'), 'needs review': ('needs review', 'Needs review'), 'cancelled': ('retired', 'Cancelled')}
STEP_WORDS = {'done': ('done', 'Done'), 'running': ('in progress', 'In progress'), 'pending': ('pending', 'Waiting'),
              'failed': ('failed', 'Failed'), 'skipped': ('skipped', 'Skipped')}
KIND_WORDS = {'first': 'First release', 'update': 'Update', 'rollback': 'Rollback'}


def data_words(shape):
    """What a release keeps, in a line: PostgreSQL 17, 2 data volumes and a background worker; or nothing."""
    parts = [shape.get('database', '')] + ([f'{len(shape["volumes"])} data volume' + ('s' if len(shape['volumes']) > 1 else '')]
                                           if shape.get('volumes') else []) + (['a background worker'] if shape.get('worker') else [])
    parts = [part for part in parts if part]
    return (', '.join(parts[:-1]) + ' and ' + parts[-1]) if len(parts) > 1 else (parts[0] if parts else 'No data (stateless)')
SIZES = [('small', 'Small', 'Half the release’s CPU and memory limits'), ('standard', 'Standard', 'The release’s own limits'),
         ('large', 'Large', 'Twice the limits')]


def state(word):
    tone, label = STATE_WORDS.get(word, ('pending', word.capitalize()))
    return status(tone, label)


def mib(value):
    return f'{int(value) >> 20:,} MiB'


def checklist(checks):
    items = ''.join(f'<li class="step {"done" if item["ok"] else "todo"}"><span class="mark" aria-hidden="true"></span>'
                    f'<span class="name">{esc(item["detail"])}</span>'
                    f'{status("done", "Passed") if item["ok"] else status("failed", "Not ready")}</li>' for item in checks)
    return f'<ol class="deploy-steps wide" aria-label="Preflight checks">{items}</ol>'


def promote_page(data, token, values):
    """Choose where and how, see every preflight result, then type the phrase."""
    source = data['source']
    base = f'/applications/{source["id"]}'
    head = (f'<section class="hero"><p class="crumb"><a href="/applications">Applications</a> · '
            f'<a href="{esc(base)}">{esc(source["project"].removeprefix("dev-"))}</a></p><h1>Promote to production</h1>'
            f'<p class="lede">Commit <code translate="no">{esc(source["version"][:12])}</code> of '
            f'<span translate="no">{esc(source["repository"])}</span>, Mac Studio run {int(source["run"])}. It ran healthy on staging; '
            'production gets the same immutable image. Nothing changes until you type the confirmation.</p></section>')
    servers = data['servers']
    if not servers:
        return head + empty('No production server accepts releases yet',
                            'An administrator enables repository releases in a production server’s agent policy '
                            '(packages.repository_release). Until then, releases stay on staging.')
    options = []
    for item in servers:
        cap = item['capacity']
        hint = (f'{mib(cap["free"])} free of {mib(cap["total"])}, {mib(cap["reserved"])} reserved by applications'
                if cap['total'] else 'No memory report yet') + ('. Recommended for this release.' if item['host'] == data['recommended'] else '')
        label = item['label'] + ('' if item['presence'] == 'online' else f' ({item["presence"]})')
        options.append((item['host'], label, hint))
    existing = data['existing']
    shape = data.get('shape') or {}
    after = ('Before its migration a recovery point is taken and proved to restore; an unhealthy release is not rolled back '
             'automatically, because an older image does not undo a migration.' if shape.get('database') else
             'An unhealthy release is rolled back automatically.')
    targets = ([('', 'A new production application', 'Creates it, routes its domain, checks health, then activates it.')] +
               [(item['id'], f'Update {item["project"]}', f'Runs {item["version"][:12]} on {item["server"]}. Stop-first replacement. '
                 + after) for item in existing])
    choose = (f'<form class="stack" method="get" action="{esc(base)}/promote">'
              + (radios('Production application', 'target', targets, data['target']) if existing else '')
              + (radios('Production server', 'server', options, data['server']) if not data['target'] else '')
              + ('' if data['target'] else
                 field('Short name', 'slug', data['slug'], hint=f'The production project becomes app-{data["slug"]}.', ident=True)
                 + field('Production domain', 'domain', values.get('domain', ''),
                         hint=(f'Optional: the automatic name is {data["slug"]}.{data["namespace"]}. A customer domain needs an A record '
                               'pointing to the server; Deploy checks it from the server.') if data['namespace'] else
                         'A customer-owned domain. Add an A record pointing to the server; Deploy checks it from the server before HTTPS.',
                         ident=True)
                 + radios('Size', 'size', SIZES, data['size']))
              + f'<div class="actions">{button("Check again", "secondary")}</div></form>')
    names = ', '.join(sorted(data['hostnames'].values())) or 'not chosen yet'
    summary = (f'<dl class="release-review"><dt>Project</dt><dd><code translate="no">{esc(data["project"])}</code></dd>'
               f'<dt>Server</dt><dd>{esc(data["server"] or "not chosen yet")}</dd><dt>Domains</dt><dd>{esc(names)}</dd>'
               f'<dt>Memory reserved</dt><dd>{mib(data["needed"])}</dd><dt>Data</dt><dd>{esc(data_words(shape))}</dd>'
               + (f'<dt>Migration</dt><dd><code translate="no">{esc(shape["migrate"])}</code></dd>' if shape.get('migrate') else '')
               + '<dt>Strategy</dt><dd>' + ('Recovery point, restore test, stop-first, migrate, health-gated' if shape.get('database')
                                             else 'Stop-first, health-gated') + '</dd></dl>')
    variables = ''.join(field(item['label'] + (' (required)' if item['required'] else ''), f'env.{item["name"]}', '',
                              'password' if item['secret'] else 'text', hint=f'{item["name"]}. Sealed to the production server only.',
                              attrs='autocomplete="off"')
                        for item in data['variables']) if not data['target'] else ''
    hidden = {'instance': source['id'], 'server': data['server'], 'slug': data['slug'], 'size': data['size'],
              'domain': values.get('domain', ''), 'target': data['target']}
    confirm = (form('release-promote', token, hidden,
                    (f'<h3>Runtime values</h3>{variables}' if variables else '') + phrase_field(data['phrase'], 'promote')
                    + f'<div class="actions">{button("Promote to production")}</div>', f'{base}/promote', 'stack')
               if data['ready'] else
               '<p class="muted">Fix the checks that are not ready, then check again. The promotion stays unavailable until every '
               'check passes.</p>')
    return (head + f'<section class="band"><h2>Where</h2>{choose}</section>'
            f'<section class="band"><h2>Preflight</h2>{summary}{checklist(data["checks"]) if data["checks"] else ""}</section>'
            f'<section class="band"><h2>Confirm</h2>{confirm}</section>')


def steps(plan):
    items = ''.join(f'<li class="step {"done" if item["status"] in ("done", "skipped") else "current" if item["status"] == "running" else "todo"}">'
                    f'<span class="mark" aria-hidden="true"></span><span class="name">{esc(item["label"])}</span>'
                    f'{status(*STEP_WORDS.get(item["status"], ("pending", item["status"])))}'
                    f'{"<span class=muted>" + esc(item["detail"]) + "</span>" if item.get("detail") else ""}</li>'
                    for item in plan['steps'])
    return f'<ol class="deploy-steps wide">{items}</ol>'


def release_page(data, token, operator):
    plan = data['release']
    title = f'{KIND_WORDS.get(plan["kind"], plan["kind"])}: {plan["project"]}'
    facts = [('State', state(plan['state'])), ('Commit', f'<code translate="no">{esc(plan["revision"][:12])}</code>'),
             ('Previous', f'<code translate="no">{esc(plan["previous"][:12])}</code>' if plan['previous'] else '—'),
             ('Server', f'<a class="text-link" href="/servers/{esc(plan["server"])}">{esc(plan["server"])}</a>'),
             ('Domains', esc(', '.join(sorted(plan['hostnames'].values())))), ('Strategy', esc(plan['strategy'].capitalize())),
             ('Requested', esc(when(plan['created'])) + (f' by {esc(plan["actor"])}' if plan.get('actor') else ''))]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    tone = {'failed': 'panel-danger', 'needs review': 'panel-danger', 'rolled back': 'panel-danger'}.get(plan['state'], 'panel-accent')
    outcome = f'<section class="panel {tone}"><h2>{esc(STATE_WORDS.get(plan["state"], ("", plan["state"]))[1])}</h2>' \
              f'<p>{esc(plan["detail"]) or "Each step appears below as it finishes; this page updates on its own."}</p></section>'
    resolve = ''
    if operator and plan['state'] == 'needs review':
        resolve = ('<section class="band"><h2>Resolve</h2><p>Deploy does not know how the last step ended, so it holds this '
                   'application’s release lock and retries nothing. Check the server (the application’s logs and its recovery '
                   'record), acknowledge the job under Activity, then record what you found.</p>'
                   + form('release-resolve', token, {'release': plan['id']},
                          field('What you found', 'note', '', required=True) + phrase_field(f'RESOLVED {plan["project"]}', 'resolve')
                          + f'<div class="actions">{button("Record and release the lock", "secondary")}</div>',
                          f'/applications/releases/{plan["id"]}', 'stack') + '</section>')
    app = f'<a class="text-link" href="/applications/{esc(plan["application"])}">Open the application</a>' if plan['application'] else ''
    return (f'<section class="hero"><p class="crumb"><a href="/applications">Applications</a> · '
            f'<a href="/applications/releases">Releases</a></p><h1>{esc(title)}</h1>'
            f'<p class="lede"><span translate="no">{esc(plan["repository"])}</span> · {app}</p></section>'
            f'{outcome}<dl class="facts facts-band">{dl}</dl><section class="band"><h2>Steps</h2>{steps(plan)}</section>{resolve}')


def releases_page(data):
    rows = ''.join(f'<tr><td>{esc(when(item["created"]))}</td><th scope="row"><a class="text-link" href="/applications/releases/{esc(item["id"])}">'
                   f'{esc(item["project"])}</a></th><td>{esc(KIND_WORDS.get(item["kind"], item["kind"]))}</td>'
                   f'<td><code translate="no">{esc(item["revision"][:12])}</code></td><td>{state(item["state"])}</td>'
                   f'<td>{esc(item["server"])}</td></tr>' for item in data['releases'])
    servers = ''.join(f'<tr><th scope="row">{esc(item["label"])}</th><td>{status(item["presence"])}</td>'
                      f'<td>{mib(item["capacity"]["free"]) if item["capacity"]["total"] else "—"}</td>'
                      f'<td>{mib(item["capacity"]["reserved"])}</td></tr>' for item in data['servers'])
    table = (f'<div class="scroll"><table><thead><tr><th scope="col">When</th><th scope="col">Application</th><th scope="col">Change</th>'
             f'<th scope="col">Commit</th><th scope="col">State</th><th scope="col">Server</th></tr></thead><tbody>{rows}</tbody></table></div>'
             if rows else empty('No production releases yet', 'Promote a repository application from its staging page once it runs '
                                'healthy there.'))
    capacity = (f'<section class="band"><h2>Production capacity</h2><div class="scroll"><table><thead><tr><th scope="col">Server</th>'
                f'<th scope="col">State</th><th scope="col">Free memory</th><th scope="col">Reserved by applications</th></tr></thead>'
                f'<tbody>{servers}</tbody></table></div></section>') if servers else ''
    return ('<section class="hero"><p class="crumb"><a href="/applications">Applications</a></p><h1>Production releases</h1>'
            '<p class="lede">Every promotion and rollback of a reviewed repository release, newest first.</p></section>'
            + table + capacity)


def release_actions(data, token, operator):
    """On an application's page: promote a staged release, or follow and roll back a production one."""
    app, spec = data['app'], data.get('release_state') or {}
    if not operator:
        return ''
    if app['kind'] == 'development' and data.get('repository') and app['status'] == 'active':
        return (f'<section class="band" id="promote"><h2>Production</h2><p>This commit ran healthy here. Promote the same '
                f'immutable image to a production server after a preflight check.</p><div class="actions">'
                f'<a class="button button-primary" href="/applications/{esc(app["id"])}/promote">Promote to production</a></div></section>')
    if not spec.get('production'):
        return ''
    history = spec.get('history', [])
    previous = next((item for item in reversed(history) if item != app['version']), '')
    latest = spec.get('latest')
    link = (f'<p>Latest release: <a class="text-link" href="/applications/releases/{esc(latest["id"])}">'
            f'{esc(KIND_WORDS.get(latest["kind"], latest["kind"]))} {esc(latest["revision"][:12])}</a> {state(latest["state"])}</p>'
            if latest else '')
    back = ''
    shape = data.get('data') or {}
    if previous and app['status'] == 'active':
        target = f'/applications/{app["id"]}'
        if shape.get('database'):
            keep = form('release-rollback', token, {'instance': app['id'], 'mode': 'image'},
                        phrase_field(f'ROLL BACK {app["project"]} TO {previous[:12]} KEEPING DATA', 'roll back')
                        + f'<div class="actions">{button("Roll back the release", "secondary")}</div>', target, 'stack')
            point = spec.get('restore_point', '')
            restore = (form('release-rollback', token, {'instance': app['id'], 'mode': 'restore'},
                            phrase_field(f'ROLL BACK {app["project"]} TO {previous[:12]} AND RESTORE {point[:8]}', 'roll back and restore')
                            + f'<div class="actions">{button("Roll back and restore the data", "secondary")}</div>', target, 'stack')
                       if point else '<p class="muted">The recovery point from before this release is not available; restore a '
                                     'recovery point from the Backups page instead.</p>')
            back = ('<details><summary>Roll back</summary>'
                    f'<p>An older image does not undo a migration. Choose how to return to <code translate="no">{esc(previous[:12])}</code>.</p>'
                    '<h3>Keep the current data</h3><p>Only if the earlier release works with the current schema. Nothing is restored.</p>'
                    + keep + '<h3>Restore the data from before this release</h3><p>Rolls back, then restores the recovery point taken '
                    'just before this release was installed. Changes made since are lost; the agent keeps a pre-restore copy. The '
                    'application comes back staged, then is activated and checked.</p>' + restore + '</details>')
        else:
            phrase = f'ROLL BACK {app["project"]} TO {previous[:12]}'
            kept = ' Data volumes are kept as they are.' if shape.get('volumes') else ' This release keeps no data, so nothing else changes.'
            back = ('<details><summary>Roll back</summary><p>Returns to the release this application ran before, stop-first, and checks '
                    'health afterwards.' + kept + '</p>'
                    + form('release-rollback', token, {'instance': app['id']}, phrase_field(phrase, 'roll back')
                           + f'<div class="actions">{button("Roll back", "secondary")}</div>', target, 'stack')
                    + '</details>')
    return f'<section class="band" id="production"><h2>Production releases</h2>{link}{back}</section>'
