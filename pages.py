"""Server-rendered pages for the multi-server dashboard. No JavaScript; every action is a form."""
import datetime as dt
import itertools
import json
import os
import time

import charts
from charts import esc, size

NAV = [('Overview', '/'), ('Servers', '/servers'), ('Applications', '/applications'), ('Customers', '/customers'),
       ('Deployments', '/deployments'), ('Backups', '/backups'), ('Activity', '/activity'), ('Settings', '/settings')]
# Short labels: five tabs share a 320-pixel screen.
TABS = [('Overview', '/'), ('Servers', '/servers'), ('Apps', '/applications'), ('Customers', '/customers'), ('More', '/more')]
# Sidebar groups, by product area: the heading shown before each entry that starts a group. NAV keeps its order.
NAV_GROUPS = {'/servers': 'Infrastructure', '/customers': 'Business', '/deployments': 'Operations', '/settings': 'Account'}
# Pages without their own navigation entry are shown under the section they belong to.
SECTION = {'/resources': '/servers', '/alerts': '/', '/audit': '/activity'}
# Detail pages: one URL per tab. The first tab is the bare path.
SERVER_TABS = [('overview', 'Overview'), ('metrics', 'Metrics'), ('settings', 'Settings')]
APP_TABS = [('overview', 'Overview'), ('metrics', 'Metrics'), ('settings', 'Settings'), ('activity', 'Activity')]
CUSTOMER_TABS = [('overview', 'Overview'), ('activity', 'Activity'), ('settings', 'Settings')]
JOURNEY = [('prospect', 'Prospect'), ('demo', 'Demo'), ('proposal', 'Proposal'), ('won', 'Won'), ('paid', 'Paid'),
           ('onboarding', 'Onboarding'), ('live', 'Live')]
TONES = {
    'online': 'good', 'active': 'good', 'live': 'good', 'succeeded': 'good', 'done': 'good', 'enrolled': 'good',
    'healthy': 'good', 'running': 'good', 'completed': 'good', 'bootstrapped': 'good', 'paid': 'good', 'won': 'good',
    'stale': 'warning', 'waiting': 'warning', 'needs review': 'warning', 'pending enrollment': 'progress', 'staged': 'warning',
    'provisioning': 'progress', 'queued': 'progress', 'dispatched': 'progress', 'in progress': 'progress', 'onboarding': 'progress',
    'awaiting first report': 'progress', 'awaiting server': 'progress', 'confirm host key': 'warning', 'ready to bootstrap': 'progress',
    'pending': 'neutral', 'skipped': 'neutral', 'suspended': 'neutral', 'retired': 'neutral', 'interrupted': 'neutral',
    'offline': 'critical', 'failed': 'critical', 'revoked': 'critical', 'unhealthy': 'critical', 'bootstrap failed': 'critical', 'cleanup required': 'critical',
    'rolled back': 'warning', 'expired': 'warning', 'lost': 'neutral', 'churned': 'neutral', 'prospect': 'neutral',
    'demo': 'progress', 'proposal': 'progress', 'paused': 'neutral',
    'protected': 'good', 'passed': 'good', 'failing': 'critical', 'overdue': 'warning', 'setting up': 'progress',
    'not tested': 'neutral', 'not configured': 'warning', 'unprotected': 'warning', 'replaced': 'neutral',
}
OK_MESSAGES = {
    'demo': 'Demo requested. It is usually ready within a minute; this page updates on its own.',
    'customer': 'Customer added.', 'queued': 'Queued. The server picks it up within a few seconds.',
    'registered': 'Server registered. Start onboarding below.', 'template': 'Template registered.',
    'saved': 'Saved.', 'promotion': 'Promotion started. Readiness checks passed.', 'extended': 'Demo extended.',
    'rolled back': 'Rollback queued: production pauses and the demo resumes.',
    'counted': 'Counted. Review what would move, then approve the selection.',
    'selected': 'Selection approved. Deploy carries on with the next stages.',
    'domain': 'DNS checked. HTTPS is enabled once every hostname points to the server.',
    'live': 'Go-live approved. Email, background jobs and webhooks are being enabled.',
    'retired': 'Demo retirement approved. It shows a paused notice from now on.',
    'retried': 'Retrying the stage.', 'paused': 'Demo paused. The prospect sees a paused notice until you resume it.',
    'resumed': 'Demo resuming. It is usually back within a minute.',
    'password': 'New password requested. Show the login again in a few seconds to share it.',
    'backup-queued': 'Backup started. This page updates when it finishes.',
    'test-queued': 'Restore test started. It restores into an isolated database and compares every table.',
    'restore-queued': 'Restore started. Deploy takes a recovery point of the current state first, restores beside the live data and swaps only once the copy is verified. The CRM comes back staged with outbound delivery off: go live when it looks right.',
    'protecting': 'Creating the backup repository. The first backup follows within a minute.',
    'recovery-queued': 'Recovery started on the replacement server. Follow it under Customers.',
    'quoted': 'Quote ready. Nothing is bought until you approve the monthly cost.',
    'purchase-queued': 'Approved. Deploy is asking the provider for the server; this page updates on its own.',
    'checked': 'Checked with the provider.', 'cancelled': 'Request cancelled. Nothing was bought.',
    'connected': 'Provider connected. Its plans and servers are loaded.',
    'deploying': 'Deploying. Each step appears below as it finishes; this page updates on its own.',
    'secrets': 'Saved. The application restarts with the new values in a few seconds.',
    'updating': 'Started. A recovery point is taken first; the result appears under History.',
    'archiving': 'Archiving. The application stops and shows a paused notice; its data is kept.',
    'deleting': 'Deleting. Containers, volumes, route and files are removed from the server; backups are kept.',
    'github': 'GitHub connected. Your repositories are listed under Applications → GitHub repositories.',
    'refreshed': 'Repository list refreshed.',
    'promoting': 'Promotion started. Each step appears below as it finishes; this page updates on its own.',
    'rolling-back': 'Rollback started. The previous release starts stop-first, then health is checked.',
    'resolved': 'Recorded. The release lock is released.',
    'approved': 'Approved. This repository can deploy builds of the pinned workflow on the pinned runner.',
    'revoked': 'Approval revoked. Running applications keep running.',
    'checked': 'Checked the repository again.', 'suggested': 'Suggestion ready. It changes nothing until you act on it.',
}
# Navigation icons: 24-unit strokes drawn inline (the CSP allows no image or font icons from elsewhere).
_ICON_PATHS = {
    '/': '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/>'
         '<rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/>',
    '/servers': '<rect x="3.5" y="4" width="17" height="6.5" rx="1.5"/><rect x="3.5" y="13.5" width="17" height="6.5" rx="1.5"/>'
                '<path d="M7.5 7.25h.01M7.5 16.75h.01"/>',
    '/applications': '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M3.5 9h17M7 6.75h.01M9.5 6.75h.01"/>',
    '/customers': '<circle cx="9" cy="8.5" r="3.25"/><path d="M3.5 19.5c.6-3.2 2.8-5 5.5-5s4.9 1.8 5.5 5"/>'
                  '<path d="M15.5 5.6a3.25 3.25 0 0 1 0 5.8M17 14.7c2 .6 3.2 2.2 3.5 4.8"/>',
    '/deployments': '<path d="M12 15.5V4.5M7.5 9 12 4.5 16.5 9"/><path d="M4.5 14.5v3a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-3"/>',
    '/backups': '<ellipse cx="12" cy="6" rx="7.5" ry="2.5"/><path d="M4.5 6v6c0 1.4 3.4 2.5 7.5 2.5s7.5-1.1 7.5-2.5V6"/>'
                '<path d="M4.5 12v6c0 1.4 3.4 2.5 7.5 2.5s7.5-1.1 7.5-2.5v-6"/>',
    '/activity': '<path d="M3.5 12h3.5l2.5-6.5 5 13 2.5-6.5h3.5"/>',
    '/settings': '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    '/more': '<path d="M4.5 7h15M4.5 12h15M4.5 17h15"/>',
    'search': '<circle cx="10.5" cy="10.5" r="6"/><path d="m15 15 5 5"/>',
    'menu': '<path d="M6 12h.01M12 12h.01M18 12h.01"/>',
}


def icon(href):
    """A decorative navigation icon; the link's text names it."""
    width = '2.6' if href == 'menu' else '1.7'
    return (f'<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="{width}" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">{_ICON_PATHS.get(href, "")}</svg>')


def tab_bar(base, tabs, current):
    """Links to a detail page's tabs. Each tab is its own URL, so forms on a tab return to it."""
    links = ''.join(f'<a href="{esc(base)}{"" if key == "overview" else "/" + key}"{" aria-current=page" if key == current else ""}>{esc(label)}</a>'
                    for key, label in tabs)
    return f'<nav class="tabbar" aria-label="Page sections">{links}</nav>'


USAGE_RANGES = (('24h', '24 hours'), ('7d', '7 days'), ('30d', '30 days'))
RANGE_SECONDS = {'1h': 3600, '24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400}


def range_picker(current, choices=USAGE_RANGES, anchor=''):
    """Time range as plain links: the page reloads with ?range=, so it needs no JavaScript."""
    links = ''.join(f'<a href="?range={key}{anchor}"{" aria-current=true" if current == key else ""}>{label}</a>'
                    for key, label in choices)
    return f'<div class="range" role="group" aria-label="Time range">{links}</div>'


def share_text(percent):
    """99.95 → '99.95%', 100.0 → '100%', None → 'No data'."""
    return 'No data' if percent is None else f'{percent:.2f}'.rstrip('0').rstrip('.') + '%'


def uptime_panel(data, label, what='reporting'):
    """A 30-day strip with its share in words. data is {'days', 'percent'} from the controller."""
    if not data or data.get('percent') is None:
        return ''
    return (f'<section class="panel uptime-panel"><div class="uptime-head"><h2>Uptime</h2><p><strong>{esc(share_text(data["percent"]))}</strong> {esc(what)}, last 30 days</p></div>'
            f'{charts.uptime_strip(data["days"], label)}<div class="uptime-axis"><span>30 days ago</span><span>Today</span></div></section>')


def rate_figure(label, counts):
    total = counts['succeeded'] + counts['failed']
    value = f'{counts["succeeded"] / total * 100:.0f}%' if total else '—'
    detail = f'{counts["succeeded"]} of {total} succeeded' if total else 'None in the last 30 days'
    return (f'<div class="figure"><span class="figure-label">{esc(label)}</span><strong>{esc(value)}</strong>'
            f'<span class="figure-note">{esc(detail)}</span></div>')


def fleet_usage(usage):
    """Overview: the whole fleet's resource use, the busiest servers, and 30 days of uptime."""
    if not usage or not usage.get('servers'):
        return ''
    chosen, series, capacity = usage['range'], usage['series'], usage['capacity']
    seconds = RANGE_SECONDS[chosen]
    count = usage['servers']
    grid = (charts.area_chart('fleet-cpu', 'CPU, average across servers', series.get('cpu', []), seconds)
            + charts.area_chart('fleet-mem', 'Memory, all servers', series.get('mem_used', []), seconds, 'bytes',
                                capacity=capacity.get('memory_total') or None)
            + charts.area_chart('fleet-in', 'Network in', series.get('net_rx', []), seconds, 'rate')
            + charts.area_chart('fleet-out', 'Network out', series.get('net_tx', []), seconds, 'rate'))
    columns = (('CPU average', 'cpu', charts.percent), ('CPU peak', 'cpu_peak', charts.percent), ('Memory average', 'mem', size),
               ('Network in', 'net_rx', charts.rate), ('Network out', 'net_tx', charts.rate))
    rows = ''.join(
        f'<tr><th scope="row"><a href="/servers/{esc(row["host"])}/metrics">{esc(row["label"])}</a></th>'
        + ''.join(f'<td class="num" data-label="{label}">{esc(fmt(row[key]) if row[key] is not None else "—")}</td>' for label, key, fmt in columns)
        + '</tr>' for row in usage.get('busiest', []))
    head = ''.join(f'<th scope="col" class="num">{label}</th>' for label, _, _ in columns)
    busiest = (f'<h3 class="sub-head">Busiest servers</h3><div class="table-card"><table class="metrics-table"><thead><tr><th scope="col">Server</th>'
               f'{head}</tr></thead><tbody>{rows}</tbody></table></div>') if rows else ''
    strips = ''.join(
        f'<li><a href="/servers/{esc(row["host"])}">{esc(row["label"])}</a>{charts.uptime_strip(row["days"], row["label"])}'
        f'<span class="uptime-share">{esc(share_text(row["percent"]))}</span></li>'
        for row in usage.get('uptime', []))
    rates = usage.get('rates', {})
    figures = (rate_figure('Deploy success', rates.get('deploys', {'succeeded': 0, 'failed': 0}))
               + rate_figure('Backup success', rates.get('backups', {'succeeded': 0, 'failed': 0})))
    return f'''<section class="band" id="usage"><div class="band-head"><h2>Fleet usage</h2>{range_picker(chosen, anchor='#usage')}</div>
      <p class="band-note">{count} server{"s" if count != 1 else ""} reporting. Memory is plotted against their combined total.</p>
      <div class="chart-grid">{grid}</div>{busiest}</section>
      <section class="band"><div class="band-head"><h2>Health, last 30 days</h2><span class="uptime-legend" aria-hidden="true"><span class="key day-up"></span>Reporting all day<span class="key day-partial"></span>Part of the day<span class="key day-down"></span>Mostly down<span class="key day-none"></span>No data</span></div>
      <div class="figures figures-2">{figures}</div>
      <ul class="uptime-list">{strips}</ul></section>'''


def pick(sections, tab):
    """The sections of one tab, or of every tab when tab is None (one long page)."""
    if tab is None:
        return ''.join(html for key, html in sections)
    return ''.join(html for key, html in sections if key == tab)


def row_menu(label, items):
    """A row's quick actions without JavaScript: links, or one-click forms that need no confirmation."""
    items = [item for item in items if item]
    if not items:
        return ''
    entries = ''.join(f'<li>{item}</li>' for item in items)
    return (f'<details class="row-menu"><summary><span class="sr-only">Actions for {esc(label)}</span>{icon("menu")}</summary>'
            f'<ul class="row-menu-list">{entries}</ul></details>')


def menu_link(label, href, external=False):
    return f'<a href="{esc(href)}"{" rel=noopener" if external else ""}>{esc(label)}</a>'


IDENT = ' autocapitalize="none" autocorrect="off" spellcheck="false"'
_ids = itertools.count(1)


def now():
    return int(time.time())


def when(epoch):
    if not epoch:
        return '—'
    delta = now() - int(epoch)
    if -60 < delta < 60:
        return 'just now'
    if 0 < delta < 3600:
        return f'{delta // 60} min ago'
    if 0 < delta < 86400:
        return f'{delta // 3600} h ago'
    return dt.datetime.fromtimestamp(int(epoch), dt.timezone.utc).strftime('%b %d, %H:%M UTC')


def until(epoch):
    seconds = int(epoch) - now()
    if seconds <= 0:
        return 'expired'
    days = seconds // 86400
    return f'{days} days left' if days > 1 else f'{max(1, seconds // 3600)} hours left'


def status(word, label=None):
    tone = TONES.get(word, 'neutral')
    return f'<span class="status status-{tone}"><span class="glyph" aria-hidden="true"></span>{esc(label or word.capitalize())}</span>'


def form(route, token, fields, controls, back, css='inline-form'):
    hidden = ''.join(f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">'
                     for key, value in {'csrf': token, 'back': back, **fields}.items())
    return f'<form class="{css}" method="post" action="/control/{esc(route)}">{hidden}{controls}</form>'


def button(label, kind='primary'):
    return f'<button class="button button-{kind}">{esc(label)}</button>'


def _hint(hint):
    """A hint rendered outside the label and linked by aria-describedby, so it is not part of the control's name."""
    if not hint:
        return '', '', ''
    hint_id = f'h{next(_ids)}'
    return f' aria-describedby="{hint_id}"', f'<span class="hint" id="{hint_id}">{esc(hint)}</span>', hint_id


def field(label, name, value='', kind='text', hint='', required=False, attrs='', ident=False):
    """A labelled input. ident=True turns off iOS capitalisation and autocorrect for names, hostnames and phrases."""
    control_id = f'f{next(_ids)}'
    described, hint_html, _ = _hint(hint)
    return (f'<div class="field"><label class="field-label" for="{control_id}">{esc(label)}</label>'
            f'<input id="{control_id}" name="{esc(name)}" type="{kind}" value="{esc(value)}"{" required" if required else ""}'
            f'{IDENT if ident else ""}{described} {attrs}>{hint_html}</div>')


def phrase_field(phrase, action='confirm'):
    """Typed confirmation. The phrase is shown as code that never wraps, and the input never autocorrects."""
    control_id = f'f{next(_ids)}'
    return (f'<div class="field"><label class="field-label" for="{control_id}">Type <code class="phrase">{esc(phrase)}</code> to {esc(action)}</label>'
            f'<input id="{control_id}" name="confirmation" type="text" required autocomplete="off"{IDENT}></div>')


def select(label, name, options, chosen='', hint='', required=False):
    control_id = f'f{next(_ids)}'
    described, hint_html, _ = _hint(hint)
    items = ''.join(f'<option value="{esc(value)}"{" selected" if value == chosen else ""}>{esc(text)}</option>'
                    for value, text in options)
    return (f'<div class="field"><label class="field-label" for="{control_id}">{esc(label)}</label>'
            f'<select id="{control_id}" name="{esc(name)}"{" required" if required else ""}{described}>{items}</select>{hint_html}</div>')


def check(label, name, checked=True, hint='', kind='checkbox', value='on'):
    control_id = f'f{next(_ids)}'
    described, hint_html, _ = _hint(hint)
    return (f'<div class="check"><input id="{control_id}" type="{kind}" name="{esc(name)}" value="{esc(value)}"{" checked" if checked else ""}{described}>'
            f'<div><label for="{control_id}">{esc(label)}</label>{hint_html}</div></div>')


def radios(legend, name, options, chosen):
    """options: (value, label, hint). A fieldset so the group has a name."""
    items = ''.join(check(label, name, value == chosen, hint, 'radio', value) for value, label, hint in options)
    return f'<fieldset class="choices"><legend>{esc(legend)}</legend>{items}</fieldset>'


def empty(title, text, action='', level=2):
    return f'<div class="empty"><h{level}>{esc(title)}</h{level}><p>{esc(text)}</p>{action}</div>'


def journey(stage, compact=False):
    keys = [key for key, _ in JOURNEY]
    position = keys.index(stage) if stage in keys else -1
    items = []
    for index, (key, label) in enumerate(JOURNEY):
        state = 'done' if index < position else 'current' if index == position else 'todo'
        current = ' aria-current="step"' if state == 'current' else ''
        done = '<span class="sr-only"> (done)</span>' if state == 'done' else ''
        items.append(f'<li class="station {state}"{current}><span class="mark" aria-hidden="true"></span><span class="name">{esc(label)}{done}</span></li>')
    off = '' if position >= 0 else f'<p class="journey-off">{status(stage)}</p>'
    line = ''
    if position >= 0:
        following = f' Next: {JOURNEY[position + 1][1]}.' if position + 1 < len(JOURNEY) else ''
        line = f'<p class="journey-text" aria-hidden="true">Stage {position + 1} of {len(JOURNEY)}: {esc(JOURNEY[position][1])}.{esc(following)}</p>'
    return f'<ol class="journey{" journey-compact" if compact else ""}" aria-label="Customer journey">{"".join(items)}</ol>{line}{off}'


def layout(title, active, body, notice='', identity='', mode='read-only', refresh=False, crumbs=None, search=''):
    """crumbs: [(label, href or None)] for the top bar; by default the section, then the title."""
    active = SECTION.get(active, active)
    # The label comes first in the markup; CSS draws the icon before it.
    nav = ''.join((f'<span class="nav-group">{esc(NAV_GROUPS[href])}</span>' if href in NAV_GROUPS else '')
                  + f'<a href="{href}"{" aria-current=page" if href == active else ""}>{esc(label)}{icon(href)}</a>' for label, href in NAV)
    # Breadcrumbs: the section, then the page, then the tab. The last one is where you are.
    section = next((label for label, href in NAV if href == active), None)
    if crumbs is None:
        crumbs = ([(section, active)] if section and section != title else []) + [(title, None)]
    trail = ''.join('<li>' + (f'<a href="{esc(href)}">{esc(label)}</a>' if href else f'<span aria-current="page">{esc(label)}</span>') + '</li>'
                    for label, href in crumbs)
    topbar = (f'<div class="topbar"><nav class="breadcrumbs" aria-label="Breadcrumb"><ol>{trail}</ol></nav>'
              f'<form class="search" role="search" method="get" action="/search">{icon("search")}<label class="sr-only" for="site-search">Search</label>'
              f'<input id="site-search" type="search" name="q" value="{esc(search)}" maxlength="80" autocomplete="off" '
              f'placeholder="Search servers, applications, customers"{IDENT}></form></div>')
    tabs = ''.join(f'<a href="{href}"{" aria-current=page" if href == active or (href == "/more" and active not in [h for _, h in TABS]) else ""}>'
                   f'<span class="tab-icon tab-{esc(href.strip("/") or "overview")}" aria-hidden="true">{icon(href)}</span>{esc(label)}</a>' for label, href in TABS)
    failed = notice.startswith('!')
    banner = (f'<div class="notice {"notice-error" if failed else "notice-ok"}" role="{"alert" if failed else "status"}">{esc(notice.lstrip("!"))}</div>'
              if notice else '')
    if refresh:
        banner += '<p class="refreshing">Work is running. This page updates every 15 seconds.</p>'
    # A refresh only while work runs and no form is open, so nothing typed is lost.
    meta = '<meta http-equiv="refresh" content="15">' if refresh else ''
    title = f'Error: {title}' if failed else title
    who = f'<p class="identity">{esc(identity)}<span>{esc(mode)}</span></p>' if identity else ''
    version = os.getenv('DEPLOY_VERSION')
    revision = os.getenv('DEPLOY_REVISION')
    deployed = os.getenv('DEPLOYED_AT')
    release = ''
    if version and revision:
        timestamp = f'<time datetime="{esc(deployed)}">{esc(deployed)}</time>' if deployed else 'Unrecorded'
        release = (f'<footer class="release-details"><span>Version {esc(version)}</span>'
                   f'<span>Commit <code>{esc(revision)}</code></span><span>Deployed {timestamp}</span></footer>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light"><meta name="theme-color" content="#f2ece2">{meta}
<title>{esc(title)} – Vlyntro Deploy</title><link rel="icon" type="image/svg+xml" href="/brand.svg">
<link rel="stylesheet" href="/style.css"></head>
<body class="app"><a href="#main" class="skip">Skip to content</a>
<header class="rail"><a class="brand" href="/"><img src="/brand.svg" width="34" height="34" alt="">
<span class="brand-name">vlyntro<span aria-hidden="true">.</span><strong>Deploy</strong></span></a>
<nav class="rail-nav" aria-label="Sections">{nav}</nav>{who}</header>
<div class="workspace">{topbar}<main id="main" class="page">{banner}{body}{release}</main></div>
<nav class="tabs" aria-label="Sections">{tabs}</nav></body></html>'''


# Attention -----------------------------------------------------------------

def attention(fleet, customers, promotions, overview, backups_data=None):
    """The things that need the operator, most important first."""
    items = []
    names = {row['id']: row['company'] for row in customers.get('customers', [])}
    for plan in promotions.get('promotions', []):
        if plan['status'] != 'in progress':
            continue
        company = names.get(plan['customer'], 'A customer')
        stage = next((item for item in plan['stages'] if item['status'] not in ('done', 'skipped')), None)
        if stage is None:
            continue
        link = f'/promotions/{plan["id"]}#stage-{stage["key"]}'
        if stage['status'] == 'failed':
            items.append(('critical', f'{company}’s promotion stopped at “{stage["label"]}”', stage.get('detail', ''), link, 'Review'))
        elif stage['key'] == 'go-live' and stage['status'] == 'pending':
            items.append(('action', f'{company} is ready to go live', 'Production is verified. Approve go-live to enable email and background jobs.', link, 'Review go-live'))
        elif stage['key'] == 'retire-demo' and stage['status'] == 'pending':
            items.append(('action', f'Retire {company}’s demo', 'Production is live. Pause the demo; it stays available for rollback.', link, 'Retire demo'))
        elif stage['key'] == 'domain' and stage['status'] in ('pending', 'waiting'):
            items.append(('action', f'{company} needs its customer domain', stage.get('detail') or 'Enter the domain and check DNS.', link, 'Set up domain'))
        elif stage['key'] == 'selection' and stage['status'] in ('pending', 'waiting'):
            items.append(('action', f'Choose what moves to production for {company}', 'Review the data selection.', link, 'Choose data'))
    for job in overview.get('jobs', []):
        if job['status'] == 'needs review':
            items.append(('critical', f'A job on {job.get("server", "local")} needs review', job.get('detail', ''), '/activity', 'Open activity'))
    silent = [server for server in fleet.get('servers', []) if server['presence'] in ('offline', 'stale')]
    if len(silent) == 1:
        server = silent[0]
        items.append(('critical' if server['presence'] == 'offline' else 'warning', f'{server["label"]} stopped reporting',
                      f'Last report {when(server.get("last_seen"))}.', f'/servers/{server["host"]}', 'Open server'))
    elif silent:
        # One item for a fleet-wide outage (usually the controller or the agents hostname), not one per server.
        names = ', '.join(server['label'] for server in silent[:3]) + (f' and {len(silent) - 3} more' if len(silent) > 3 else '')
        items.append(('critical' if any(server['presence'] == 'offline' for server in silent) else 'warning',
                      f'{len(silent)} servers stopped reporting', f'{names}. If every server stopped at once, check the agents hostname first.',
                      '/servers', 'Open servers'))
    for server in fleet.get('servers', []):
        if server['presence'] in ('pending enrollment', 'awaiting first report'):
            items.append(('action', f'Finish onboarding {server["label"]}', 'The server is registered but not reporting yet.',
                          f'/servers/{server["host"]}', 'Continue onboarding'))
        summary = server.get('summary') or {}
        if summary.get('oom'):
            items.append(('critical', f'{summary["oom"]} container(s) on {server["label"]} ran out of memory', 'Raise the limit or fix the leak.',
                          f'/servers/{server["host"]}', 'Open server'))
    for customer in customers.get('customers', []):
        active = [row for row in customer['instances'] if row['kind'] == 'demo' and row['status'] == 'active']
        for demo in active:
            if demo['expires_at'] - now() < 3 * 86400:
                items.append(('warning', f'{customer["company"]}’s demo expires in {until(demo["expires_at"]).replace(" left", "")}',
                              'Extend it or let it pause automatically.', f'/customers/{customer["id"]}', 'Open customer'))
        if customer['stage'] in ('won', 'paid') and not customer.get('promotion') and active:
            items.append(('action', f'{customer["company"]} has {"paid" if customer["stage"] == "paid" else "signed"}. Promote their CRM to production.',
                          'Register their VPS, then start the guided promotion.', f'/customers/{customer["id"]}', 'Start promotion'))
    for row in (backups_data or {}).get('repositories', []):
        state, name = protection(row), row.get('company') or row['project']
        link = f'/backups/{row["server"]}/{row["project"]}'
        if state in ('failing', 'overdue'):
            items.append(('critical', f'{name}’s backups are {state}', (row.get('policy') or {}).get('detail') or 'No recent successful backup.',
                          link, 'Open backups'))
        elif row.get('test') and row['test']['status'] == 'failed':
            items.append(('critical', f'{name}’s restore test failed', row['test'].get('detail', ''), link, 'Open backups'))
    for item in (backups_data or {}).get('unprotected', []):
        items.append(('warning', f'{item.get("company") or item["project"]} has no offsite backups', 'Protect it from the Backups page.',
                      '/backups', 'Open backups'))
    order = {'critical': 0, 'action': 1, 'warning': 2}
    return sorted(items, key=lambda item: order[item[0]])


def attention_list(items, limit=8, level=3):
    if not items:
        return ''
    # Secondary buttons: the hero owns the single primary action on the page.
    rows = ''.join(f'''<li class="attention-{kind}"><div><h{level}>{esc(title)}</h{level}><p>{esc(detail)}</p></div>
        <a class="button button-{"secondary" if kind in ("action", "critical") else "quiet"}" href="{esc(link)}">{esc(cta)}</a></li>'''
                   for kind, title, detail, link, cta in items[:limit])
    return f'<ul class="attention" aria-label="Needs your attention">{rows}</ul>'


# Overview --------------------------------------------------------------------

def overview(fleet, customers, promotions, ops, backups_data=None, extra=(), upcoming_html='', usage=None):
    order = {'critical': 0, 'action': 1, 'warning': 2}
    items = sorted(attention(fleet, customers, promotions, ops, backups_data) + list(extra), key=lambda item: order[item[0]])
    servers = fleet.get('servers', [])
    online = sum(row['presence'] == 'online' for row in servers)
    people = customers.get('customers', [])
    live = sum(row['stage'] == 'live' for row in people)
    demos = sum(1 for row in people for inst in row['instances'] if inst['kind'] == 'demo' and inst['status'] == 'active')
    lead = ''
    if items:
        kind, headline, detail, link, cta = items[0]
        others = len(items) - 1
        lede = detail + (f' {others} more thing{"s" if others != 1 else ""} below.' if others else '')
        lead = f'<a class="button button-primary hero-cta" href="{esc(link)}">{esc(cta)}</a>'
        items = items[1:]
    elif not servers:
        headline, lede = 'Connect your first server', 'Register a server to start hosting demos and customer CRMs.'
    else:
        headline = 'Everything is running'
        lede = f'{online} of {len(servers)} servers reporting, {demos} demo{"s" if demos != 1 else ""} open, {live} customer{"s" if live != 1 else ""} live.'
    stages = {key: [row for row in people if row['stage'] == key] for key, _ in JOURNEY}
    pipeline = ''.join(f'<li><a href="/customers#stage-{key}"><span class="count">{len(stages[key])}</span><span>{esc(label)}</span></a></li>'
                       for key, label in JOURNEY)
    fleet_rows = server_rows(servers, level=3)
    names = {row['id']: row['company'] for row in people}
    activity = ''.join(f'<li><span class="activity-what">{esc(row["event"].capitalize())}: {esc(row["action"])} '
                       f'<strong>{esc(names.get(row["project"], row["project"]))}</strong></span><span class="activity-when">{esc(when(row["at"]))}</span></li>'
                       for row in ops.get('audit', [])[:8])
    later = f'<h2 class="attention-head">Also waiting on you</h2>{attention_list(items)}' if items else ''
    return f'''<section class="hero"><h1>{esc(headline)}</h1><p class="lede">{esc(lede)}</p>{lead}</section>
      {later}
      <section class="band"><div class="band-head"><h2>Customer pipeline</h2><a href="/customers/new-demo" class="button button-{"secondary" if lead else "primary"}">Create a demo</a></div>
      <ol class="pipeline">{pipeline}</ol></section>
      <section class="band"><div class="band-head"><h2>Servers</h2><a href="/servers" class="text-link">All servers</a></div>{fleet_rows}</section>
      {fleet_usage(usage)}{upcoming_html}<section class="band"><div class="band-head"><h2>Recent activity</h2><a href="/activity" class="text-link">All activity</a></div>
      <ul class="activity">{activity or "<li>No activity yet.</li>"}</ul></section>'''


def server_rows(servers, level=2):
    if not servers:
        return empty('No servers yet', 'Buy a server through a connected provider, or connect one you already have.',
                     '<a class="button button-primary" href="/servers/new">Add a server</a>', level)
    rows = []
    for row in servers:
        summary = row.get('summary') or {}
        meters = ''
        if summary:
            meters = (charts.meter('CPU', summary.get('cpu_percent'), 100, f'{summary.get("cpu_count", "?")} vCPU')
                      + charts.meter('Memory', summary.get('memory_used'), summary.get('memory_total'),
                                     f'{size(summary.get("memory_used"))} of {size(summary.get("memory_total"))}')
                      + charts.meter('Disk', summary.get('disk_used'), summary.get('disk_total'),
                                     f'{size(summary.get("disk_used"), 0)} of {size(summary.get("disk_total"), 0)}'))
        place = ', '.join(filter(None, (row.get('provider'), row.get('location'))))
        rows.append(f'''<li class="server-row"><a class="server-name" href="/servers/{esc(row["host"])}"><strong>{esc(row["label"])}</strong>
          <span>{esc(place or row["host"])}</span></a>{status(row["presence"])}
          <div class="server-meters">{meters or '<p class="muted">Waiting for the first report.</p>'}</div>
          <div class="server-trend">{charts.sparkline(row.get("cpu", []), f'{row["label"]} CPU')}<span class="muted">CPU, 24 h</span></div>
          {row_menu(row["label"], [menu_link("Open", f'/servers/{row["host"]}'), menu_link("Metrics", f'/servers/{row["host"]}/metrics'),
                                   menu_link("Settings", f'/servers/{row["host"]}/settings')])}</li>''')
    return f'<ul class="servers">{"".join(rows)}</ul>'


# Customers -------------------------------------------------------------------

def instance_line(row, linked=True):
    host = next(iter(row['hostnames'].values()), '') if row['hostnames'] else ''
    if not host:
        link = '<span class="muted">No domain yet</span>'
    elif linked:
        link = f'<a href="https://{esc(host)}" class="text-link" rel="noopener">{esc(host)}</a>'
    else:
        # Plain text on the board: a link under the card link is too easy to mis-tap and opens the prospect's live demo.
        link = f'<span class="instance-host">{esc(host)}</span>'
    extra = f', {until(row["expires_at"])}' if row['kind'] == 'demo' and row['status'] == 'active' else ''
    kind = 'Demo' if row['kind'] == 'demo' else 'Production'
    return f'<li class="instance"><span class="instance-kind">{kind}</span>{status(row["status"])}{link}<span class="muted">{esc(row["server"])}{esc(extra)}</span></li>'


def customers(data):
    people = data.get('customers', [])
    if not people:
        return ('<section class="hero"><h1>Customers</h1><p class="lede">Each customer moves from demo to their own production CRM.</p></section>'
                + empty('No customers yet', 'Create a demo for a prospect. Deploy adds the customer for you.',
                        '<a class="button button-primary" href="/customers/new-demo">Create a demo</a>'))
    columns = []
    for key, label in JOURNEY + [('lost', 'Lost'), ('churned', 'Churned'), ('paused', 'Paused')]:
        members = [row for row in people if row['stage'] == key]
        if not members and key in ('lost', 'churned', 'paused'):
            continue
        cards = ''.join(f'''<li class="customer-card"><div class="card-head"><a href="/customers/{esc(row["id"])}"><strong>{esc(row["company"])}</strong>
            <span>{esc(row["contact"] or row["email"] or "No contact yet")}</span></a>{row_menu(row["company"], [
                menu_link("Open", f'/customers/{row["id"]}'), menu_link("Activity", f'/customers/{row["id"]}/activity'),
                menu_link("Create a demo", f'/customers/new-demo?customer={row["id"]}')])}</div>
            <ul class="instances">{"".join(instance_line(item, False) for item in row["instances"][:2])}</ul></li>''' for row in members)
        columns.append(f'''<section class="stage-column" id="stage-{key}" aria-labelledby="stage-{key}-h">
          <h2 id="stage-{key}-h">{esc(label)} <span class="count">{len(members)}</span></h2>
          <ul>{cards or '<li class="stage-empty">None</li>'}</ul></section>''')
    return f'''<section class="hero hero-row"><div><h1>Customers</h1><p class="lede">{len(people)} customers from first demo to live production.</p></div>
      <a class="button button-primary" href="/customers/new-demo">Create a demo</a></section>
      <div class="board">{"".join(columns)}</div>'''


def new_demo(data, token, chosen='', template_name='', values=None):
    """Two steps when there is more than one CRM: choose the template (a GET), then fill in its branding and modules."""
    values = values or {}
    submitted = bool(values)
    templates = [row for row in data.get('templates', []) if row['status'] == 'active']
    if not templates:
        return ('<section class="hero"><h1>Create a demo</h1></section>'
                + empty('Register a CRM template first', 'Templates come from each CRM repository’s package manifest.',
                        '<a class="button button-primary" href="/settings#templates">Register a template</a>'))
    latest = {}
    for row in templates:
        latest.setdefault(row['name'], row)
    customer_query = f'&customer={esc(chosen)}' if chosen else ''
    if template_name not in latest:
        if len(latest) > 1:
            options = ''.join(f'''<li><a class="template-option" href="/customers/new-demo?template={esc(name)}{customer_query}">
                <strong>{esc(row["title"])}</strong><span>Version {esc(row["version"])}. {len(row["modules"])} optional module{"s" if len(row["modules"]) != 1 else ""}:
                {esc(", ".join(spec["label"] for spec in row["modules"].values()) or "none")}.</span></a></li>''' for name, row in latest.items())
            return ('<section class="hero"><h1>Create a demo</h1><p class="lede">Choose the CRM to show. Its branding options and modules come next.</p></section>'
                    f'<section class="band"><h2>Which CRM?</h2><ul class="template-options">{options}</ul></section>')
        template_name = next(iter(latest))
    template = latest[template_name]
    hosts = [(row['host'], f'{row["label"]} ({row["presence"]})') for row in data.get('hosts', [])
             if row['capabilities'].get('packages')]
    people = [('', 'New customer')] + [(row['id'], row['company']) for row in data.get('customers', [])
                                       if row['stage'] in ('prospect', 'demo', 'proposal')]
    value = lambda name, default='': values.get(name, default)
    picked = lambda name, default=True: (name in values) if submitted else default

    def brand(key, spec):
        kind = {'color': 'color', 'url': 'url'}.get(spec.get('type'), 'text')
        label = 'Name shown in the CRM' if key == 'company' else spec['label']
        return field(label, f'branding.{key}', value(f'branding.{key}', '#2A6F4E' if kind == 'color' else ''), kind,
                     'Leave empty to use the company name' if key == 'company' else '', ident=kind == 'url')
    branding = ''.join(brand(key, spec) for key, spec in template['branding'].items())
    modules = ''.join(check(spec['label'], f'module.{key}', picked(f'module.{key}')) for key, spec in template['modules'].items())
    modules_html = f'<fieldset class="choices"><legend>Modules</legend>{modules}</fieldset>' if modules else ''
    domain = data.get('settings', {}).get('demo_domain', 'demo.vlyntro.com')
    another = (f' <a class="text-link" href="/customers/new-demo{"?customer=" + esc(chosen) if chosen else ""}">Choose another CRM</a>'
               if len(latest) > 1 else '')
    change = f'<p class="chosen-template">{esc(template["title"])}, version {esc(template["version"])}{another}</p>'
    body = f'''
      <fieldset><legend>Customer</legend>
        {select('Customer', 'customer', people, value('customer', chosen), hint='Pick an existing prospect, or leave “New customer” and fill in the details below.')}
        <div class="grid-2">{field('Company name', 'company', value('company'), hint='Only for a new customer')}
        {field('Contact name', 'contact', value('contact'))}</div>
        <div class="grid-2">{field('Contact email', 'email', value('email'), kind='email')}{field('Vlyntro CRM company ID', 'crm_ref', value('crm_ref'), hint='Optional. Links sales events from Vlyntro CRM.', ident=True)}</div>
      </fieldset>
      <fieldset><legend>CRM</legend>{change}
        <div class="grid-2">{branding}</div>
        {modules_html}
      </fieldset>
      <fieldset><legend>Demo</legend>
        <div class="grid-2">{field('Short name', 'slug', value('slug'), hint=f'Becomes name.{domain}. Leave empty to use the company name.', ident=True)}
        {field('Length in days', 'days', value('days', '14'), 'number', attrs='min="1" max="90" inputmode="numeric"')}</div>
        <div class="grid-2">{select('Server', 'server', [('', 'Choose automatically')] + hosts, value('server'))}
        {field('Demo login email', 'login_email', value('login_email'), kind='email', hint='Defaults to demo@name.example')}</div>
        <div class="checks">{check('Sample data', 'sample_data', picked('sample_data'), 'Synthetic records, tagged so they never reach production')}
        {check('Access gate', 'gate', picked('gate'), 'A second password in front of the demo, so it is never public')}</div>
        <p class="assurance">Email, automations and webhooks cannot leave a demo: it runs on a network with no internet access and never receives production keys.</p>
      </fieldset>
      <div class="actions">{button('Create demo')}<a class="button button-quiet" href="/customers">Cancel</a></div>'''
    return (f'<section class="hero"><h1>Create a demo</h1><p class="lede">A branded, isolated CRM with sample data and a private login, ready in about a minute.</p></section>'
            + form('demo-create', token, {'template': template_name, 'version': template['version']}, body, '/customers/new-demo', 'wizard'))


def customer(data, token, operator, values=None, tab=None, hosting=''):
    """One customer. tab picks Overview, Activity or Settings (hosting joins Settings); None shows every section."""
    values = values or {}
    row = data['customer']
    settings_back = f'/customers/{row["id"]}/settings' if tab else f'/customers/{row["id"]}'
    demos = [item for item in row['instances'] if item['kind'] == 'demo']
    production = [item for item in row['instances'] if item['kind'] == 'production']
    panels = []
    for item in demos + production:
        host = next(iter(item['hostnames'].values()), '')
        actions = ''
        if operator:
            back = f'/customers/{row["id"]}'
            buttons, risky = [], ''
            if item['status'] == 'active':
                buttons.append(form('reveal', token, {'instance': item['id']}, button('Show login', 'secondary'), back))
            if item['kind'] == 'demo' and item['status'] in ('active', 'suspended'):
                buttons.append(form('demo-extend', token, {'instance': item['id'], 'days': '7'}, button('Add 7 days', 'quiet'), back))
            if item['status'] == 'suspended' and item['kind'] == 'demo':
                buttons.append(form('demo-resume', token, {'instance': item['id']}, button('Resume demo', 'quiet'), back))
            if item['status'] == 'active' and item['kind'] == 'demo':
                # Both cut off a prospect who may be using the demo right now, so they sit behind a disclosure.
                risky = f'''<details class="danger-zone"><summary>Pause or reset the login</summary>
                  <p>Pausing shows the prospect a paused notice until you resume it. Their data is kept.</p>
                  {form('demo-suspend', token, {'instance': item['id']}, button('Pause demo', 'danger'), back)}
                  <p>A new password signs out everyone using the current login. Share the new one afterwards.</p>
                  {form('login-rotate', token, {'instance': item['id']}, button('Create a new password', 'quiet'), back)}</details>'''
            actions = f'<div class="panel-actions">{"".join(buttons)}</div>{risky}'
        facts = [('Status', status(item['status'])), ('Address', f'<a class="text-link" href="https://{esc(host)}" rel="noopener">{esc(host)}</a>' if host else 'Not assigned'),
                 ('Server', f'<a class="text-link" href="/servers/{esc(item["server"])}">{esc(item["server"])}</a>'),
                 ('Template', esc(f'{item["template"]} {item["version"]}'))]
        if item['kind'] == 'demo':
            facts.append(('Expires', esc(until(item['expires_at']))))
            facts.append(('Modules', esc(', '.join(item['spec'].get('modules', [])) or 'None')))
        dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
        panels.append(f'<section class="panel"><h2>{"Demo" if item["kind"] == "demo" else "Production"}</h2><dl class="facts">{dl}</dl>{actions}</section>')
    promote = ''
    active_demo = next((item for item in demos if item['status'] in ('active', 'suspended')), None)
    plan = row.get('promotion')
    if plan:
        promote = f'''<section class="panel panel-accent"><h2>Promotion to production</h2><p>{status(plan["status"])} Updated {esc(when(plan["updated"]))}.</p>
          <a class="button button-primary" href="/promotions/{esc(plan["id"])}">Open promotion</a></section>'''
    elif active_demo and operator:
        hosted = {}
        for person in data.get('customers', []):
            for item in person['instances']:
                if item['status'] not in ('retired', 'deleted'):
                    hosted.setdefault(item['server'], []).append(person['company'])
        def describe(item):
            names = sorted(set(hosted.get(item['host'], [])))
            return f'{item["label"]} (empty)' if not names else f'{item["label"]} (hosts {", ".join(names[:2])}{" and more" if len(names) > 2 else ""})'
        hosts = [(item['host'], describe(item)) for item in data.get('hosts', [])
                 if item['capabilities'].get('packages') and item['presence'] == 'online']
        closed = row['stage'] in ('won', 'paid', 'onboarding', 'live')
        package = next((item for item in data.get('templates', []) if item['name'] == active_demo['template']
                        and item['version'] == active_demo['version']), {})
        modes = package.get('promotion') or ['clean']
        if not hosts:
            promote = ('<section class="panel panel-accent"><h2>Promote to production</h2>'
                       + empty('No production server is ready', 'Buy or connect the customer’s server. It appears here once its agent reports.',
                               f'<a class="button button-primary" href="/servers/new/buy?customer={esc(data["customer"]["id"])}">Buy a server</a>'
                               '<a class="button button-quiet" href="/servers/new/existing">Connect an existing one</a>') + '</section>')
        else:
            controls = (select('Production server', 'server', [('', 'Choose a server')] + hosts, values.get('server', ''),
                               hint='Use the customer’s dedicated VPS. Servers already hosting other customers are labelled.', required=True)
                        + radios('What moves', 'mode', [choice for choice in (
                            ('clean', 'Clean start', 'Branding and modules only. Production starts empty.'),
                            ('selective', 'Selective', 'Also the real records the customer entered during the demo. Synthetic records never move.'))
                            if choice[0] in modes], values.get('mode', 'clean'))
                        + field('Customer administrator email', 'owner_email', values.get('owner_email', row['email']), 'email', 'Receives the production owner login'))
            if not closed:
                controls += field('Reason to promote before the sale closes', 'override', values.get('override', ''),
                                  hint='Required while the deal is not won or paid. Recorded in the audit log.', required=True)
            controls += f'<div class="actions">{button("Start promotion")}</div>'
            promote = (f'<section class="panel panel-accent"><h2>Promote to production</h2>'
                       f'<p>Moves this CRM to its own server with fresh secrets. Nothing changes for the customer until you approve go-live.</p>'
                       + form('promotion-start', token, {'instance': active_demo['id']}, controls, f'/customers/{row["id"]}', 'stack') + '</section>')
    stage_form = ''
    if operator:
        stage_form = ('<section class="panel"><h2>Customer stage</h2><p>Stages usually follow Vlyntro CRM events. '
                      'A manual change needs a reason for the audit log.</p>'
                      + form('customer-stage', token, {'customer': row['id']},
                             '<div class="grid-2">' + select('Stage', 'stage', [(key, label) for key, label in JOURNEY] + [('lost', 'Lost'), ('paused', 'Paused')], values.get('stage', row['stage']))
                             + field('Reason', 'reason', values.get('reason', ''), required=True) + '</div>' + button('Update stage', 'secondary'),
                             settings_back, 'stack') + '</section>')
    history = ''.join(f'<li><span class="activity-what">{esc(item["event"].capitalize())}: {esc(item["action"])}'
                      f'{" — " + esc(item["detail"]) if item.get("detail") else ""}</span><span class="activity-when">{esc(when(item["at"]))}</span></li>'
                      for item in data.get('history', [])[:20])
    contact = ', '.join(filter(None, (row['contact'], row['email'])))
    settings = stage_form + hosting
    if tab == 'settings' and not settings:
        settings = empty('Nothing to change here', 'Operators can change the stage and record revenue.')
    sections = [('overview', f'''<div class="columns">{"".join(panels) or empty("No demo yet", "Create a branded demo for this customer.", f'<a class="button button-primary" href="/customers/new-demo?customer={esc(row["id"])}">Create a demo</a>')}{promote}</div>'''),
                ('activity', f'<section class="band"><h2>History</h2><ul class="activity">{history or "<li>No history yet.</li>"}</ul></section>'),
                ('settings', settings)]
    tabs = tab_bar(f'/customers/{row["id"]}', CUSTOMER_TABS, tab) if tab else ''
    return f'''<section class="hero"><p class="crumb"><a href="/customers">Customers</a></p><h1>{esc(row["company"])}</h1>
      <p class="lede">{esc(contact or "No contact recorded")}</p>{journey(row["stage"]) if tab in (None, 'overview') else ''}{tabs}</section>
      {pick(sections, tab)}'''


def credentials(data, back):
    rows = [('Address', data.get('url', '')), ('Gate user name', data.get('gate_user', '')), ('Email', data.get('email', '')),
            ('Password', data.get('password', ''))]
    dl = ''.join(f'<div><dt>{esc(label)}</dt><dd><code class="secret">{esc(value)}</code></dd></div>' for label, value in rows if value)
    expires = dt.datetime.fromtimestamp(int(data['expires']), dt.timezone.utc).strftime('%b %d, %H:%M UTC')
    help_text = ('Enter the staging gate user name and password when the browser asks.'
                 if data.get('repository_stage') else
                 'The gate asks for the gate user name and password first, then the CRM asks for the email and password.')
    return f'''<section class="hero"><h1>{esc(data["purpose"].capitalize())}</h1>
      <p class="lede">Share these over a private channel. Deploy keeps an encrypted copy until {esc(expires)}; each view is recorded in the audit log.</p></section>
      <section class="panel"><dl class="facts facts-wide">{dl}</dl>
      <p class="muted">{help_text}</p>
      <a class="button button-primary" href="{esc(back)}">Done</a></section>'''


# Promotion -------------------------------------------------------------------

def promotion(plan, token, operator):
    stations = []
    current = plan.get('current')
    for index, item in enumerate(plan['stages'], 1):
        is_current = item['key'] == current and plan['status'] == 'in progress'
        body = f'<p>{esc(item["detail"])}</p>' if item.get('detail') else ''
        evidence = item.get('evidence', {})
        if evidence.get('counts') and item['status'] == 'waiting':
            counts = ''.join(f'<li><strong>{esc(value)}</strong> {esc(key.replace("_", " "))}</li>' for key, value in evidence['counts'].items())
            body += f'<ul class="counts">{counts}</ul>'
        if evidence.get('warnings'):
            body += ''.join(f'<p class="warning-text">{esc(text)}</p>' for text in evidence['warnings'])
        if is_current and operator:
            body += stage_form(plan, item, token)
        gate = item['kind'] == 'approval'
        stations.append((item['status'], f'''<li id="stage-{esc(item["key"])}" class="stop stop-{esc(item["status"])}{" stop-gate" if gate else ""}{" stop-current" if is_current else ""}"
            {' aria-current="step"' if is_current else ''}><span class="stop-mark" aria-hidden="true"></span>
            <div class="stop-body"><h3><span class="stop-number">{index}.</span> {esc(item["label"])} {stage_status(item, is_current)}</h3>{body}</div></li>'''))
    # Completed stages fold away while the promotion runs, so the open gate is near the top on a phone.
    finished = 0
    while finished < len(stations) and stations[finished][0] in ('done', 'skipped'):
        finished += 1
    route = ''.join(html for _, html in stations)
    if plan['status'] == 'in progress' and finished >= 2:
        route = (f'<details class="done-stages"><summary>{finished} of {len(stations)} stages done</summary>'
                 f'<ol class="route">{"".join(html for _, html in stations[:finished])}</ol></details>'
                 f'<ol class="route" start="{finished + 1}" aria-label="Remaining stages">{"".join(html for _, html in stations[finished:])}</ol>')
    else:
        route = f'<ol class="route" aria-label="Promotion stages">{route}</ol>'
    customer_record = plan.get('customer_record', {})
    destination = plan.get('destination', {})
    rollback = ''
    if operator and plan['status'] in ('in progress', 'completed'):
        rollback = f'''<details class="danger-zone" id="rollback"><summary>Roll back this promotion</summary>
          <p>Pauses production and resumes the demo. Production data is kept, not deleted. Revert any DNS records you changed.</p>
          {form('promotion-rollback', token, {'plan': plan['id']}, phrase_field(f'ROLLBACK {plan["destination_project"]}', 'roll back') + button('Roll back', 'danger'), f'/promotions/{plan["id"]}', 'stack')}</details>'''
    mode = 'Selective: configuration and approved customer records' if plan['mode'] == 'selective' else 'Clean start'
    return f'''<section class="hero"><p class="crumb"><a href="/customers/{esc(plan["customer"])}">{esc(customer_record.get("company", "Customer"))}</a></p>
      <h1>Promote to production</h1><p class="lede">{esc(plan["data"]["source_project"])} to {esc(plan["destination_project"])} on
      {esc(destination.get("label") or plan["destination_server"])}. {esc(mode)}.</p>{status(plan["status"])}</section>
      <section id="stages"><h2 class="sr-only">Stages</h2>{route}</section>{rollback}'''


def promotion_running(plan):
    return plan['status'] == 'in progress' and any(item['status'] == 'running' for item in plan['stages'])


def stage_status(item, is_current):
    if is_current and item['status'] in ('pending', 'waiting'):
        return status('waiting', 'Needs your approval' if item['kind'] == 'approval' else 'Needs your input')
    return status(item['status'])


def stage_form(plan, item, token):
    back = f'/promotions/{plan["id"]}'
    key = item['key']
    if item['status'] == 'failed':
        return form('promotion-retry', token, {'plan': plan['id']}, button('Retry this stage', 'secondary'), back)
    if key == 'selection':
        if plan['mode'] == 'clean':
            return form('promotion-select', token, {'plan': plan['id']},
                        '<p>Nothing from the demo database moves. Production starts with the package defaults, the demo’s branding and modules, and a new owner login.</p>'
                        + button('Confirm clean start'), back, 'stack')
        counts = item.get('evidence', {}).get('counts')
        controls = ('<fieldset class="choices"><legend>Move to production</legend>'
                    + check('Configuration', 'scope.configuration', True, 'Settings, pipelines and templates')
                    + check('Customer records entered during the demo', 'scope.customer', True, 'Synthetic sample records are always excluded')
                    + '</fieldset>')
        if counts and item['status'] == 'waiting':
            controls += '<input type="hidden" name="confirm" value="on">' + button('Approve this selection')
        else:
            controls += button('Count what would move', 'secondary')
        return form('promotion-select', token, {'plan': plan['id']}, controls, back, 'stack')
    if key == 'domain':
        roles = plan.get('manifest', {}).get('roles', ['app'])
        address = plan.get('destination', {}).get('address') or 'the server address'
        primary = plan['manifest'].get('primary')
        hosts = ''.join(field(f'{role.capitalize()} hostname', f'host.{role}', plan['data'].get('hostnames', {}).get(role, ''),
                              hint='Required, for example crm.customer.com' if role == primary else 'Optional',
                              required=role == primary, ident=True, attrs='inputmode="url"') for role in roles)
        records = (f'<p>Ask the customer (or their DNS host) to create an A record for each hostname pointing to <code>{esc(address)}</code>. '
                   'Lower the TTL to 300 seconds a day ahead if the domain already serves another site.</p>')
        dns = item.get('evidence', {}).get('dns', {})
        found = ''.join(f'<li>{esc(host)}: {esc(", ".join(value.get("addresses", [])) or "no record yet")} {status("done" if value.get("ready") else "waiting", "Ready" if value.get("ready") else "Not yet")}</li>'
                        for host, value in dns.items())
        return records + (f'<ul class="counts">{found}</ul>' if found else '') + form(
            'promotion-domain', token, {'plan': plan['id']},
            hosts + field('Skip the DNS check (reason)', 'dns_override', hint='Only when DNS is managed elsewhere; recorded in the audit log')
            + button('Check DNS and enable HTTPS'), back, 'stack')
    if key == 'go-live':
        phrase = f'GO LIVE {plan["destination_project"]}@{plan["destination_server"]}'
        supplied = ''.join(field(entry['label'], f'supply.{entry["name"]}', kind='password' if entry['secret'] else 'text',
                                 hint='Sealed for the server; Deploy cannot read it back', attrs='autocomplete="off"', ident=True)
                           for entry in plan.get('manifest', {}).get('supplied', []))
        return ('<p>Go-live turns on email, background jobs and webhooks for the customer. Production keys go straight to the server, encrypted.</p>'
                + form('promotion-approve', token, {'plan': plan['id']}, supplied
                       + phrase_field(phrase, 'go live') + button('Go live'), back, 'stack'))
    if key == 'retire-demo':
        phrase = f'RETIRE {plan["data"]["source_project"]}'
        return form('promotion-approve', token, {'plan': plan['id']},
                    '<p>The demo address shows a paused notice. It stays on its server for 14 days in case you need to roll back.</p>'
                    + phrase_field(phrase, 'retire the demo') + button('Retire demo'), back, 'stack')
    if item['status'] == 'running':
        return '<p class="muted">Working. Progress appears here automatically.</p>'
    return ''


# Servers -----------------------------------------------------------------------

def onboarding_panel(server, record, settings, fingerprint, token, operator):
    if not operator:
        return ''
    back = f'/servers/{server["host"]}'
    if record is None:
        return f'''<section class="panel panel-accent"><h2>Onboard this server</h2>
          <ol class="steps"><li>Create a one-time bootstrap key and paste it into the provider’s SSH key field when you order the VPS.</li>
          <li>Enter the address the provider sends you and confirm the server’s fingerprint.</li><li>Approve the bootstrap. Deploy installs everything and removes its key.</li></ol>
          {form("onboard-begin", token, {"server": server["host"]}, button("Create bootstrap key"), back)}</section>'''
    steps = []
    steps.append(f'<li class="done-step"><h3>Bootstrap key</h3><p>Paste this public key into the provider’s SSH key field for root:</p><pre class="public-key">{esc(record["public_key"])}</pre></li>'
                 if record.get('public_key') else '')
    if not server.get('address'):
        steps.append('<li><h3>Address</h3>' + form('server-update', token, {'host': server['host']},
                                                   field('Public IP address', 'address', required=True, ident=True, attrs='inputmode="decimal"') + button('Save address'), back) + '</li>')
    elif record['status'] in ('awaiting server', 'bootstrap failed') or (
            not record.get('candidates') and record['status'] not in ('ready to bootstrap', 'bootstrapped')):
        steps.append(f'<li><h3>Host key</h3><p>Once the VPS has booted, fetch its host key from <code>{esc(server["address"])}</code>.</p>'
                     + form('onboard-scan', token, {'server': server['host']}, field('SSH port', 'port', '22', 'number', attrs='min="1" max="65535" inputmode="numeric"') + button('Fetch host key'), back) + '</li>')
    if record['status'] == 'confirm host key' and record.get('candidates'):
        options = [(value, value) for value in record['candidates']]
        steps.append('<li><h3>Confirm the fingerprint</h3><p>Compare with the fingerprint in the provider’s console or welcome email. Choose the one that matches exactly.</p>'
                     + form('onboard-trust', token, {'server': server['host']}, select('Fingerprint', 'fingerprint', options) + button('It matches'), back, 'stack') + '</li>')
    if record['status'] == 'ready to bootstrap':
        steps.append(f'<li><h3>Bootstrap</h3><p>Host key pinned: <code>{esc(record["host_key"])}</code>. The controller connects once, removes its key from the server first, installs Docker, the agent, the managed proxy and the firewall, then hardens SSH and checks the settings SSH actually applies.</p>'
                     + form('review', token, {'server': 'controller', 'project': server['host'], 'action': 'bootstrap'}, button('Review bootstrap'), back) + '</li>')
    if record['status'] in ('bootstrapped',):
        steps.append('<li class="done-step"><h3>Bootstrapped</h3><p>The bootstrap key was removed and SSH hardening verified. The agent reports within a minute.</p></li>')
    if record['status'] == 'bootstrap failed':
        steps.append('<li><h3>Bootstrap failed</h3><p>Check the audit log for the step that stopped. The server removed the bootstrap key and the controller destroyed its copy; create a new one to retry.</p>'
                     + form('onboard-begin', token, {'server': server['host']}, button('Create a new bootstrap key', 'secondary'), back) + '</li>')
    if record['status'] == 'cleanup required':
        phrase = f'KEY REMOVED {server["host"]}'
        steps.append('<li><h3>Remove the bootstrap key</h3><p>The bootstrap stopped before the server confirmed removing its key, so the key may still let root in. '
                     'The controller kept it only to remove it.</p>'
                     + form('review', token, {'server': 'controller', 'project': server['host'], 'action': 'bootstrap-cleanup'},
                            button('Review key removal'), back)
                     + f'<p>If SSH no longer answers, remove the line ending in <code>vlyntro-deploy-bootstrap-{esc(server["host"])}</code> from '
                     '<code>/root/.ssh/authorized_keys</code> in the provider console, or rebuild the server, then confirm here.</p>'
                     + form('onboard-discard', token, {'server': server['host']},
                            field(f'Type {phrase}', 'confirmation', required=True, ident=True) + button('Confirm key removed', 'secondary'), back, 'stack')
                     + '</li>')
    return f'<section class="panel panel-accent"><h2>Onboarding</h2><p>Controller fingerprint <code>{esc(fingerprint)}</code></p><ol class="steps">{"".join(steps)}</ol></section>'


def server(detail, onboarding_data, token, operator, tab=None, manage=''):
    """One server. tab picks Overview, Metrics or Settings (manage is the Settings content); None shows every section."""
    row, summary = detail['server'], detail.get('summary') or {}
    record = next((item for item in onboarding_data.get('onboarding', []) if item['server'] == row['host']), None)
    ranges = ''.join(f'<a href="?range={key}"{" aria-current=true" if detail.get("range") == key else ""}>{label}</a>'
                     for key, label in (('1h', '1 hour'), ('24h', '24 hours'), ('7d', '7 days'), ('30d', '30 days')))
    seconds = {'1h': 3600, '24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400}.get(detail.get('range'), 86400)
    series = detail.get('series', {})
    charts_html = ''
    if summary:
        mem_rows = series.get('mem_used', [])
        charts_html = f'''<section class="band"><div class="band-head"><h2>Resource use</h2><div class="range" role="group" aria-label="Time range">{ranges}</div></div><div class="chart-grid">
          {charts.area_chart('cpu', 'CPU', series.get('cpu', []), seconds)}
          {charts.area_chart('mem', 'Memory', mem_rows, seconds, 'bytes', capacity=summary.get('memory_total'))}
          {charts.area_chart('disk', 'Root disk', series.get('disk_used', []), seconds, 'bytes', capacity=summary.get('disk_total'))}
          {charts.area_chart('net', 'Network in', series.get('net_rx', []), seconds, 'rate')}</div></section>'''
    forecast = detail.get('forecasts', {}).get('disk', {})
    outlook = ''
    if summary and forecast.get('days') is not None:
        days = forecast['days']
        horizon = 'more than a year' if days > 365 else f'about {round(days)} days'
        outlook = f'<p class="outlook">At the current growth, the disk fills in {horizon}.</p>'
    elif summary:
        outlook = '<p class="outlook">Disk use is not growing over the last 30 days.</p>'
    facts = [('Status', status(row['presence'])), ('Provider', esc(row.get('provider') or '—')), ('Location', esc(row.get('location') or '—')),
             ('Address', esc(row.get('address') or 'Not recorded')), ('Environment', esc(row.get('environment', '').capitalize())),
             ('Agent key', f'<code>{esc(row.get("key_fingerprint") or "Not enrolled")}</code>'),
             ('System', esc(', '.join(filter(None, (summary.get('system', {}).get('os'), 'Docker ' + summary.get('system', {}).get('docker', '?')))) if summary else '—'))]
    dl = ''.join(f'<div{" class=wide" if label in ("Agent key", "System") else ""}><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    projects = {}
    for item in (detail.get('snapshot') or {}).get('containers', []):
        if not item.get('oneoff'):
            projects.setdefault(item.get('project') or item['name'], []).append(item)
    findings = detail.get('isolation', {})
    rows = ''.join(f'''<tr><th scope="row">{esc(name)}</th><td>{sum(m["state"] == "running" for m in members)} of {len(members)}</td>
        <td>{esc(size(sum(m.get("memory_bytes") or 0 for m in members)))}</td><td>{esc(isolation_word(findings.get(name, [])))}</td>
        <td>{sum(m.get("restart_count") or 0 for m in members)}</td></tr>''' for name, members in sorted(projects.items()))
    apps = f'''<section class="band"><h2>Applications</h2><div class="scroll"><table><thead><tr><th scope="col">Project</th><th scope="col">Running</th>
      <th scope="col">Memory</th><th scope="col">Isolation</th><th scope="col">Restarts</th></tr></thead><tbody>{rows}</tbody></table></div></section>''' if rows else ''
    onboarding = (onboarding_panel(row, record, onboarding_data.get("settings", {}), onboarding_data.get("controller_fingerprint", ""), token, operator)
                  if row["status"] != "enrolled" else "")
    if tab == 'metrics' and not charts_html:
        charts_html = empty('No metrics yet', 'Charts appear once the agent sends its first report.')
    sections = [('overview', onboarding), ('overview', f'<section class="panel"><dl class="facts">{dl}</dl>{outlook}</section>'),
                ('overview', uptime_panel(detail.get('uptime'), row['label'])),
                ('metrics', charts_html), ('overview', apps), ('settings', manage)]
    if tab == 'settings' and not manage:
        sections.append(('settings', empty('Nothing to set here', 'Ownership, cost and maintenance appear once the server is registered.')))
    tabs = tab_bar(f'/servers/{row["host"]}', SERVER_TABS, tab) if tab else ''
    return f'''<section class="hero"><p class="crumb"><a href="/servers">Servers</a></p><h1>{esc(row["label"])}</h1>
      <p class="lede">{esc(row.get("purpose") or row["host"])}</p>{tabs}</section>{pick(sections, tab)}'''


def isolation_word(findings):
    import isolation
    grade = isolation.grade(findings)
    return {'exposed': 'Exposed', 'weak': 'Weak', 'review': 'Review', 'good': 'Good', 'strong': 'Strong'}[grade]


# Other sections --------------------------------------------------------------

def applications(data):
    sections = []
    for entry in data.get('servers', []):
        rows = ''.join(f'''<tr><th scope="row">{esc(item["name"])}</th><td>{esc(item["budget"] or "—")}</td><td>{len(item["services"])}</td>
            <td>{esc(size(item["memory"]))}</td><td>{esc(size(item["limit"]) if item["limit"] else "None")}{" (" + str(item["unlimited"]) + " without)" if item["unlimited"] else ""}</td>
            <td>{sum(svc.get("restart_count") or 0 for svc in item["services"])}</td><td>{"Yes" if item["managed"] else "No"}</td></tr>'''
                       for item in entry['projects'])
        sections.append(f'''<section class="band"><h2>{esc(entry["server"]["label"])}</h2>{f'<div class="scroll"><table><thead><tr><th scope="col">Project</th><th scope="col">Budget</th><th scope="col">Services</th><th scope="col">Memory now</th><th scope="col">Memory limits</th><th scope="col">Restarts</th><th scope="col">Managed limits</th></tr></thead><tbody>{rows}</tbody></table></div>' if rows else '<p class="muted">No running applications reported.</p>'}</section>''')
    return ('<section class="hero"><h1>Applications</h1><p class="lede">Compose projects discovered on every server.</p></section>'
            + (''.join(sections) or empty('No applications yet', 'Applications appear once a server reports.')))


def resources(data, token, operator):
    blocks = []
    for entry in data.get('servers', []):
        analysis = entry.get('analysis')
        if not analysis:
            continue
        total, usable, after = analysis['total'], analysis['usable'], analysis['after']
        measured = analysis['measured']
        bar = charts.segmented([('In use now', measured, 'used'), ('Limit headroom', max(0, after['limits'] - measured), 'headroom'),
                                ('Unallocated', max(0, usable - max(after['limits'], measured)), 'free')], usable,
                               f'{entry["server"]["label"]} memory allocation')
        warnings = ''.join(f'<li>{esc(text)}</li>' for text in analysis['warnings'])
        blocks.append(f'''<section class="band"><div class="band-head"><h2>{esc(entry["server"]["label"])}</h2>
          <span class="muted">{esc(size(usable))} usable of {esc(size(total))}</span></div>{bar}
          {f'<ul class="warnings">{warnings}</ul>' if warnings else ''}</section>''')
    budget_rows = []
    allocated = {}
    for entry in data.get('servers', []):
        for item in (entry.get('analysis') or {}).get('budgets', []):
            allocated[item['name']] = allocated.get(item['name'], 0) + item['after']
    for item in data.get('budgets', []):
        used = allocated.get(item['name'], 0)
        edit = form('budget', token, {'name': item['name']}, field('Budget', 'memory', size(item['memory']).replace(' GiB', 'g').replace(' MiB', 'm'),
                                                                    attrs='aria-label="Budget for ' + esc(item['name']) + '"') + button('Save', 'quiet'),
                    '/resources', 'inline-form compact') if operator else esc(size(item['memory']))
        budget_rows.append(f'<tr><th scope="row">{esc(item["name"])}</th><td>{charts.meter("Allocated", used, item["memory"], size(used) + " of limits")}</td><td>{edit}</td></tr>')
    return f'''<section class="hero"><h1>Resources</h1><p class="lede">Limits live in each project’s Compose files, so redeploys keep them.
      Budgets are planning figures from the consolidation plan, not measured requirements.</p></section>
      {"".join(blocks) or empty("No capacity data yet", "Capacity appears once servers report.")}
      <section class="band"><h2>Planning budgets</h2><div class="scroll"><table><thead><tr><th scope="col">Group</th><th scope="col">Allocated limits</th><th scope="col">Budget</th></tr></thead>
      <tbody>{"".join(budget_rows)}</tbody></table></div></section>'''


def deployments(ops, customers_data):
    rows = ''.join(f'''<tr><td>{esc(when(job["updated"]))}</td><th scope="row">{esc(job["project"])}</th><td>{esc(job.get("server", "local"))}</td>
        <td>{esc(job["action"])}</td><td>{status(job["status"])}</td><td>{esc(job.get("detail", ""))}</td></tr>'''
                   for job in ops.get('jobs', []) if job['action'] in ('provision', 'route', 'go-live', 'redeploy', 'release', 'resources', 'bootstrap'))
    return ('<section class="hero"><h1>Deployments</h1><p class="lede">Provisioning, releases, routes and limit changes, newest first. '
            'Images are always pinned by digest and built in CI, never on a server.</p></section>'
            + (f'<div class="scroll"><table><thead><tr><th scope="col">When</th><th scope="col">Project</th><th scope="col">Server</th><th scope="col">Change</th>'
               f'<th scope="col">Result</th><th scope="col">Detail</th></tr></thead><tbody>{rows}</tbody></table></div>' if rows
               else empty('No deployments yet', 'Demos, promotions and releases appear here.')))


KIND_LABELS = {'scheduled': 'Scheduled', 'manual': 'Manual', 'pre-deploy': 'Before a deployment', 'pre-migration': 'Before a migration',
               'pre-restore': 'Before a restore', 'pre-delete': 'Before deletion', 'controller': 'Controller'}


def upcoming(epoch):
    seconds = int(epoch) - now()
    if seconds <= 60:
        return 'due now'
    if seconds < 3600:
        return f'in {seconds // 60} min'
    if seconds < 2 * 86400:
        return f'in {seconds // 3600} h'
    return f'in {seconds // 86400} days'


def duration(seconds):
    seconds = float(seconds or 0)
    if seconds < 60:
        return f'{seconds:.1f} s' if seconds < 10 else f'{round(seconds)} s'
    return f'{int(seconds // 60)} min {round(seconds % 60)} s'


def whole(value):
    """Numbers a server reported, rendered only as integers."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def protection(row):
    """One word for an instance's backup state, judged against its own schedule."""
    policy, latest = row.get('policy') or {}, row.get('latest')
    if not policy.get('enabled'):
        return 'paused'
    if policy.get('failures'):
        return 'failing'
    if not latest:
        return 'setting up'
    if now() - latest['created'] > 2 * policy.get('every', 86400) + 3600:
        return 'overdue'
    return 'protected'


def since(epoch):
    """Relative time that stays short for older points (when() switches to a full date after a day)."""
    seconds = now() - int(epoch or 0)
    if seconds < 3600:
        return f'{max(1, seconds // 60)} min ago'
    if seconds < 48 * 3600:
        return f'{seconds // 3600} h ago'
    return f'{seconds // 86400} days ago'


def restore_word(test):
    if not test:
        return status('not tested', 'Not tested')
    return status(test['status']) + f'<span class="cell-note">{esc(since(test["at"]))}</span>'


def backup_menu(row, name, token, operator):
    """Quick actions for one protected CRM. Backing up needs no confirmation; restores stay on the detail page."""
    target = f'/backups/{row["server"]}/{row["project"]}'
    now = (form('backup-now', token, {'server': row['server'], 'project': row['project']}, '<button class="menu-item">Back up now</button>',
                '/backups', 'menu-form') if operator else '')
    return row_menu(name, [menu_link('Open', target), now, menu_link('Server', f'/servers/{row["server"]}')])


def backups(data, token, operator):
    if not data.get('configured'):
        action = '<a class="button button-primary" href="/settings#backups">Connect the backup server</a>' if operator else ''
        return ('<section class="hero"><h1>Backups</h1><p class="lede">Every customer CRM is backed up to the Synology over Tailscale, '
                'into its own encrypted repository that its server can add to but never delete from.</p></section>'
                + empty('The backup server is not connected', 'Install the Vlyntro backup server on the Synology, then add its '
                        'addresses in Settings. The Synology runbook walks through it.', action))
    rows = data.get('repositories', [])
    states = [protection(row) for row in rows]
    latest = max((row['latest']['created'] for row in rows if row.get('latest')), default=0)
    upcoming_runs = [row['next_run'] for row in rows if row.get('next_run')]
    failing = states.count('failing') + states.count('overdue')
    untested = sum(1 for row in rows if not row.get('test') or row['test']['status'] != 'passed')
    if failing:
        headline = f'{failing} backup{"s need" if failing != 1 else " needs"} attention'
    elif not rows:
        headline = 'No CRM is protected yet'
    else:
        headline = f'{len(rows)} CRM{"s are" if len(rows) != 1 else " is"} protected'
    parts = [f'Latest successful backup {when(latest)}.' if latest else 'No backup has completed yet.']
    if upcoming_runs:
        parts.append(f'Next scheduled {upcoming(min(upcoming_runs))}.')
    if rows:
        parts.append('Every CRM passed its latest restore test.' if not untested
                     else f'{untested} without a passing restore test yet.')
    usage = data.get('usage') or {}
    storage = ''
    if usage.get('total'):
        used = usage['total'] - usage['free']
        sizes = sorted(usage.get('repositories', {}).values(), reverse=True)
        storage = ('<section class="panel storage"><h2>Synology storage</h2>'
                   + charts.meter('Backup volume', used, usage['total'],
                                  f'{size(used, 0)} used of {size(usage["total"], 0)}, {size(usage["free"], 0)} free')
                   + f'<p class="muted">Measured {esc(when(usage.get("measured")))}. {len(sizes)} repositories, '
                   + f'{esc(size(sum(sizes)))} in total.</p></section>')
    items = []
    for row, state in zip(rows, states):
        point = row.get('latest')
        policy = row.get('policy') or {}
        name = row.get('company') or row['project']
        facts = [('Latest backup', esc(since(point['created'])) if point else 'None yet'),
                 ('Duration', esc(duration(point['seconds'])) if point else '—'),
                 ('Recovery points', str(row['points'])),
                 ('Repository size', esc(size(row['bytes']))),
                 ('Next backup', esc(upcoming(row['next_run'])) if row.get('next_run') else 'Paused'),
                 ('Restore test', restore_word(row.get('test')))]
        dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
        problem = (f'<p class="backup-problem">{esc(policy.get("detail", ""))}</p>'
                   if state == 'failing' and policy.get('detail') else '')
        items.append(f'<li class="backup-row"><div class="backup-name"><a href="/backups/{esc(row["server"])}/{esc(row["project"])}">'
                     f'<strong>{esc(name)}</strong></a><span>{esc(row["project"])} on {esc(row["server"])}</span></div>{status(state)}'
                     f'<dl class="backup-facts">{dl}</dl>{problem}{backup_menu(row, name, token, operator)}</li>')
    protected = (f'<section class="band"><h2>Protected CRMs</h2><ul class="backups">{"".join(items)}</ul></section>' if items else '')
    unprotected = ''
    if data.get('unprotected'):
        lines = ''.join(
            f'<li><div><strong>{esc(item.get("company") or item["project"])}</strong>'
            f'<span class="muted"> {esc(item["project"])} on {esc(item["server"])}</span></div>'
            + (form('backup-protect', token, {'server': item['server'], 'project': item['project']}, button('Protect now', 'secondary'), '/backups')
               if operator else status('unprotected'))
            + '</li>' for item in data['unprotected'])
        unprotected = ('<section class="band"><h2>Not protected</h2><p>Production CRMs without offsite backups. New CRMs are protected '
                       f'automatically; these predate it, or their server has no backup policy yet.</p><ul class="plain-list">{lines}</ul></section>')
    point = (data.get('controller') or {}).get('latest')
    when_text = f', most recently {when(point["created"])} ({size(point["bytes"])})' if point else ' once the backup server is reachable'
    controller_actions = ''
    if operator:
        controller_actions = ('<div class="panel-actions">'
                              + form('controller-backup-now', token, {}, button('Back up Deploy now', 'secondary'), '/backups')
                              + form('controller-backup-reveal', token, {}, button('Show recovery credentials', 'quiet'), '/backups')
                              + '</div>')
    controller_panel = ('<section class="panel"><h2>Vlyntro Deploy itself</h2><p>Its database, identity and secrets are backed up to '
                        f'their own repository{esc(when_text)}. Keep the recovery credentials in the password manager: they rebuild '
                        f'Deploy if this server is lost.</p>{controller_actions}</section>')
    activity = ''.join(f'<li><span class="activity-what">{esc(job["action"].replace("-", " ").capitalize())}: '
                       f'{esc(job["project"].replace("backup:", "").replace(":", " "))} {status(job["status"])}</span>'
                       f'<span class="activity-when">{esc(when(job["updated"]))}</span></li>' for job in data.get('jobs', [])[:10])
    return (f'<section class="hero"><h1>{esc(headline)}</h1><p class="lede">{esc(" ".join(parts))}</p></section>'
            + protected + unprotected + f'<div class="columns">{storage}{controller_panel}</div>'
            + f'<section class="band"><h2>Recent backup activity</h2><ul class="activity">{activity or "<li>Nothing yet.</li>"}</ul></section>')


def backup_detail(data, token, operator):
    repository, policy = data['repository'], data.get('policy') or {}
    instance = data.get('instance') or {}
    server, project = repository['server'], repository['project']
    name = instance.get('company') or project
    back = f'/backups/{server}/{project}'
    target = {'server': server, 'project': project}
    points, tests = data.get('points', []), data.get('tests', [])
    latest = points[0] if points else None
    retention = json.loads(policy.get('retention') or '{}')
    keeps = ', '.join(f'{value} {key}' for key, value in retention.items() if value) or 'Defaults'
    actions = ''
    if operator:
        actions = ('<div class="hero-actions">' + form('backup-now', token, target, button('Back up now'), back)
                   + (form('backup-test', token, target, button('Test the latest recovery point', 'secondary'), back) if points else '')
                   + '</div>')
    account = f'<code>{esc(repository["user"])}</code>' + (f', rotated {esc(when(repository["rotated"]))}' if repository.get('rotated') else '')
    facts = [('Latest backup', esc(when(latest['created'])) + f' ({esc(duration(latest["seconds"]))})' if latest else 'None yet'),
             ('Next backup', esc(upcoming(policy['last_run'] + policy['every'])) if policy.get('enabled') else 'Paused'),
             ('Frequency', f'Every {policy.get("every", 86400) // 3600} hours'),
             ('Keeps', esc(keeps)),
             ('Restore test', restore_word(tests[0] if tests else None)),
             ('Recovery points', str(len(points))),
             ('Repository size', esc(size(sum(p['added'] for p in points)))),
             ('NAS account', account)]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    tested = {}
    for item in reversed(tests):
        tested[item['backup']] = item
    rows = []
    for point in points:
        manifest = json.loads(point.get('manifest') or '{}')
        verdict = tested.get(point['snapshot'])
        test_cell = status(verdict['status']) if verdict else '<span class="muted">Not tested</span>'
        rows.append(f'<tr><th scope="row">{esc(when(point["created"]))}<span class="cell-note">{esc(KIND_LABELS.get(point["origin"], point["origin"]))}</span></th>'
                    f'<td>{esc(size(point["added"]))}<span class="cell-note">of {esc(size(point["bytes"]))}</span></td>'
                    f'<td>{esc(duration(point["seconds"]))}</td>'
                    f'<td>{whole(manifest.get("rows")):,} rows<span class="cell-note">{whole(manifest.get("tables")):,} tables, '
                    f'{whole(point["files"]):,} files</span></td>'
                    f'<td>{test_cell}</td><td><code>{esc(point["snapshot"][:8])}</code></td></tr>')
    if rows:
        table = ('<div class="scroll"><table class="points"><thead><tr><th scope="col">Recovery point</th><th scope="col">Added</th>'
                 '<th scope="col">Duration</th><th scope="col">Contents</th><th scope="col">Restore test</th><th scope="col">ID</th></tr></thead>'
                 f'<tbody>{"".join(rows)}</tbody></table></div>')
    else:
        table = empty('No recovery points yet', 'The first backup runs within a minute of protection.', level=3)
    test_items = []
    for item in tests[:5]:
        checks = ''.join((f'<li class="check-ok"><span class="glyph" aria-hidden="true"></span><span class="sr-only">Passed: </span>'
                          if c['ok'] else f'<li class="check-failed">{status("failed")} ')
                         + f'{esc(c["check"].capitalize())}: {esc(c["detail"])}</li>' for c in item['checks'])
        test_items.append(f'<li><p>{status(item["status"])} {esc(when(item["at"]))}, in {esc(duration(item["seconds"]))}, recovery point '
                          f'<code>{esc(item["backup"][:8])}</code></p><ul class="checks-list">{checks}</ul></li>')
    manage, chooser = '', ''
    if operator:
        options = [(p['snapshot'], f'{when(p["created"])}, {KIND_LABELS.get(p["origin"], p["origin"]).lower()} ({p["snapshot"][:8]})')
                   for p in points]
        if options:
            chooser = form('backup-test', token, target, select('Recovery point to test', 'snapshot', options)
                           + button('Test this recovery point', 'secondary'), back, 'inline-form test-chooser')
        keep_fields = ''.join(field(label, f'keep_{key}', str(retention.get(key, 0)), 'number', attrs='min="0" max="400" inputmode="numeric"')
                              for key, label in (('last', 'Latest'), ('daily', 'Daily'), ('weekly', 'Weekly'), ('monthly', 'Monthly')))
        policy_form = form('backup-policy', token, target,
                           '<div class="grid-2">'
                           + field('Back up every (hours)', 'every_hours', str(policy.get('every', 86400) // 3600), 'number',
                                   attrs='min="1" max="168" inputmode="numeric"')
                           + field('Restore test every (days)', 'verify_days', str(policy.get('verify_every', 604800) // 86400), 'number',
                                   attrs='min="1" max="90" inputmode="numeric"')
                           + f'</div><fieldset class="choices"><legend>Keep</legend><div class="grid-4">{keep_fields}</div></fieldset>'
                           + check('Pause scheduled backups', 'paused', not policy.get('enabled', 1),
                                   'Recovery points before deployments and restores still run')
                           + button('Save backup policy', 'secondary'), back, 'stack')
        restore = ''
        if options:
            restore = ('<p class="hint">The current data is kept: Deploy restores beside it, verifies every table and volume, then '
                       'swaps. If anything fails it puts the current data back. The CRM restarts staged, with outbound delivery off, '
                       'until you go live again.</p>'
                       + form('backup-restore', token, target,
                           select('Recovery point', 'snapshot', [('', 'Choose a recovery point')] + options, required=True)
                           + phrase_field(f'RESTORE {project}@{server}', 'restore')
                           + button('Restore this recovery point', 'danger'), back, 'stack'))
        targets = [(item['host'], item['label']) for item in data.get('targets', [])]
        if targets and instance.get('id'):
            recover = form('backup-recover', token, {'instance': instance['id']},
                           select('Replacement server', 'target', [('', 'Choose an onboarded server')] + targets, required=True,
                                  hint='The CRM comes up staged, with email and background jobs off until go-live.')
                           + select('Recovery point', 'snapshot', options, next((p['snapshot'] for p in points if p.get('verify_status') == 'passed'),
                                                                                points[0]['snapshot'] if points else ''),
                                    hint='Only points Deploy recorded. The newest one that passed a restore test is chosen.')
                           + field('Type RECOVER, the project and the replacement server, for example '
                                   f'RECOVER {project}@new-server', 'confirmation', required=True, ident=True, attrs='autocomplete="off"')
                           + button('Recover onto the replacement', 'danger'), back, 'stack')
        else:
            recover = '<p class="muted">Register and onboard a replacement server with backups enabled to recover onto it.</p>'
        manage = (f'<section class="band"><h2>Backup policy</h2>{policy_form}</section>'
                  '<details class="danger-zone" id="restore"><summary>Restore or recover</summary>'
                  '<h3>Restore in place</h3><p>Replaces the CRM’s database and files with the chosen recovery point. Deploy takes a '
                  f'recovery point of the current state first, so a restore can be undone. The CRM restarts.</p>{restore}'
                  '<h3>Recover onto a replacement server</h3><p>For a lost or compromised server. The CRM is rebuilt from its backup with '
                  'its original secrets, the repository moves to the replacement and the old server’s backup password stops working.</p>'
                  f'{recover}</details>')
    return (f'<section class="hero"><p class="crumb"><a href="/backups">Backups</a></p><h1>{esc(name)}</h1>'
            f'<p class="lede">{esc(project)} on {esc(server)}. Encrypted in its own repository on the Synology; its server can add '
            f'recovery points but never delete them.</p>{status(protection({"policy": policy, "latest": latest}))}'
            + (f'<p class="backup-problem" role="status">{policy["failures"]} failed attempt{"s" if policy["failures"] != 1 else ""}. '
               f'Last error: {esc(policy.get("detail") or "not recorded")}</p>' if policy.get('failures') else '')
            + f'{actions}</section>'
            f'<section class="panel"><dl class="facts">{dl}</dl></section>'
            f'<section class="band"><h2>Recovery points</h2>{table}</section>'
            '<section class="band"><h2>Restore tests</h2><p>Each test restores into a throwaway database with no network, then compares every '
            f'table’s row count with the counts recorded when the backup was taken.</p><ul class="tests">{"".join(test_items) or "<li>No restore test yet.</li>"}</ul>{chooser}</section>'
            + manage)


def backup_settings(data, token, operator):
    values = data.get('settings', {})
    connected = status('active' if data.get('configured') else 'not configured', 'Connected' if data.get('configured') else 'Not connected')
    if not operator:
        return f'<section class="band" id="backups"><h2>Backup server</h2><p>{connected}</p></section>'
    retention = values.get('retention', {})
    keep_fields = ''.join(field(label, f'keep_{key}', str(retention.get(key, 0)), 'number', attrs='min="0" max="400" inputmode="numeric"')
                          for key, label in (('last', 'Latest'), ('daily', 'Daily'), ('weekly', 'Weekly'), ('monthly', 'Monthly')))
    controls = ('<div class="grid-2">'
                + field('Backup server address', 'servers_url', values.get('servers_url', ''), hint='Append-only listener, for example https://nas.tailnet.ts.net:8000',
                        ident=True, attrs='inputmode="url"')
                + field('Maintenance address', 'maintenance_url', values.get('maintenance_url', ''), hint='Port 8001, reachable from Deploy only',
                        ident=True, attrs='inputmode="url"') + '</div><div class="grid-2">'
                + field('Registrar address', 'registrar_url', values.get('registrar_url', ''), hint='Port 8002', ident=True, attrs='inputmode="url"')
                + field('Restic image', 'restic_image', values.get('restic_image', ''), hint='Pinned by digest', ident=True) + '</div><div class="grid-2">'
                + field('Back up every (hours)', 'every_hours', str(values.get('every', 86400) // 3600), 'number', attrs='min="1" max="168" inputmode="numeric"')
                + field('Restore test every (days)', 'verify_days', str(values.get('verify_every', 604800) // 86400), 'number',
                        attrs='min="1" max="90" inputmode="numeric"')
                + f'</div><fieldset class="choices"><legend>Default retention</legend><div class="grid-4">{keep_fields}</div></fieldset>'
                + field('Failure notifications', 'webhook_url', values.get('webhook_url', ''), hint='A Slack or Teams incoming webhook, or an email relay (https)',
                        ident=True, attrs='inputmode="url"')
                + '<div class="grid-2">'
                + field('Secondary copy (optional)', 'secondary', values.get('secondary', ''), hint='s3:https://host/bucket, ideally with object lock', ident=True)
                + field('Secondary access key', 'secondary_access_key', '', hint='Leave empty to keep the saved key', ident=True, attrs='autocomplete="off"')
                + '</div>'
                + field('Secondary secret key', 'secondary_secret_key', '', 'password', 'Sealed; Deploy cannot show it again', attrs='autocomplete="off"')
                + button('Save backup settings', 'secondary'))
    return (f'<section class="band" id="backups"><h2>Backup server</h2><p>{connected} Before connecting, copy Deploy’s key into the backup '
            f'server’s <code>trust/controller.pub</code>:</p><pre class="public-key">{esc(data.get("controller_key", ""))}</pre>'
            + form('backup-settings', token, {}, controls, '/settings', 'stack') + '</section>')


def alerts(items):
    return ('<section class="hero"><h1>Alerts</h1><p class="lede">Derived from the latest server reports, jobs and the customer pipeline. '
            'Configurable thresholds and notifications are not built yet.</p></section>'
            + (attention_list(items, 50, level=2) or empty('No alerts', 'Every server is reporting and nothing is waiting on you.')))


def audit(data, customers_data=None):
    verified, broken = data.get('chain', (0, None))
    names = {row['id']: row['company'] for row in (customers_data or {}).get('customers', [])}
    chain = (f'{status("done", "Chain verified")} {verified} entries, each linked to the one before.' if broken is None
             else f'{status("failed", "Chain broken")} Entry {broken} does not match its predecessor. Investigate before trusting later entries.')
    rows = ''.join(f'''<tr><td>{esc(when(row["at"]))}</td><td>{esc(row.get("actor", ""))}</td><td>{esc(row.get("server", ""))}</td>
        <th scope="row">{esc(names.get(row["project"], row["project"]))}</th><td>{esc(row["action"])}</td><td>{esc(row["event"])}</td><td>{esc(row.get("detail", ""))}</td></tr>'''
                   for row in data.get('entries', []))
    return f'''<section class="hero"><h1>Audit log</h1><p class="lede">Every privileged action, approval and credential view.</p><p>{chain}</p></section>
      <div class="scroll"><table><thead><tr><th scope="col">When</th><th scope="col">Who</th><th scope="col">Server</th><th scope="col">Target</th>
      <th scope="col">Action</th><th scope="col">Event</th><th scope="col">Detail</th></tr></thead><tbody>{rows}</tbody></table></div>'''


def settings(lifecycle_data, onboarding_data, token, operator):
    values = lifecycle_data.get('settings', {})
    templates = ''.join(f'<tr><th scope="row">{esc(row["title"])}</th><td>{esc(row["version"])}</td><td>{esc(", ".join(row["roles"]))}</td>'
                        f'<td>{esc(", ".join(row["promotion"]))}</td><td>{esc(when(row["at"]))}</td></tr>' for row in lifecycle_data.get('templates', []))
    lifecycle_form = template_form = onboarding_form = ''
    if operator:
        lifecycle_form = ''.join(form('lifecycle-setting', token, {'key': key}, field(label, 'value', values.get(key, ''), kind, ident=kind == 'text') + button('Save', 'quiet'),
                                      '/settings', 'inline-form') for key, label, kind in
                                 (('demo_domain', 'Demo domain', 'text'), ('demo_days', 'Default demo length (days)', 'number')))
        template_form = form('template-register', token, {}, '<div class="field"><label class="field-label" for="manifest">Package manifest (vlyntro-package.json)</label>'
                             '<textarea id="manifest" name="manifest" rows="8" required spellcheck="false" autocapitalize="none" autocorrect="off" aria-describedby="manifest-hint"></textarea>'
                             '<span class="hint" id="manifest-hint">Images must be pinned by digest. Unknown keys are refused.</span></div>'
                             + button('Register template'), '/settings', 'stack')
        current = onboarding_data.get('settings', {})
        onboarding_form = form('onboard-settings', token, {},
                               '<div class="grid-2">' + field('Agent connection', 'controller_url', current.get('controller_url', ''), hint='The service-token hostname agents use', ident=True, attrs='inputmode="url"')
                               + field('Allowed registries', 'registries', ', '.join(current.get('registries', [])), hint='Comma separated image prefixes', ident=True) + '</div>'
                               + '<div class="grid-2">' + field('Proxy image', 'caddy_image', current.get('caddy_image', ''), hint='Pinned by digest', ident=True)
                               + field('Archive helper image', 'archive_image', current.get('archive_image', ''), hint='Pinned by digest', ident=True) + '</div>'
                               + '<div class="grid-2">' + field('Certificate email', 'acme_email', current.get('acme_email', ''), 'email')
                               + select('Certificates', 'tls', [('acme', 'Public (Let’s Encrypt)'), ('internal', 'Internal CA, for test servers')], current.get('tls', 'acme')) + '</div>'
                               + button('Save onboarding settings', 'secondary'), '/settings', 'stack')
    jump = ''.join(f'<li><a href="#{key}">{label}</a></li>' for key, label in (
        ('demos', 'Demos'), ('packages', 'Packages'), ('providers', 'Server providers'), ('spending', 'Spending'), ('dns', 'Domains'), ('github', 'GitHub'),
        ('backups', 'Backups'), ('advanced', 'Advanced')))
    return f'''<section class="hero"><h1>Settings</h1><nav aria-label="Settings sections"><ul class="jump">{jump}</ul></nav></section>
      <section class="band" id="demos"><h2>Demos</h2>{lifecycle_form or esc(json.dumps(values))}</section>
      <section class="band" id="templates"><h2>Registered packages</h2><div class="scroll"><table><thead><tr><th scope="col">Template</th><th scope="col">Version</th>
      <th scope="col">Hostnames</th><th scope="col">Promotion</th><th scope="col">Added</th></tr></thead><tbody>{templates or '<tr><td colspan="5">None yet</td></tr>'}</tbody></table></div>{template_form}</section>
      <details class="band" id="advanced"><summary>Advanced</summary>
      <h2>Server onboarding</h2><p>Controller fingerprint <code>{esc(onboarding_data.get("controller_fingerprint", ""))}</code></p>{onboarding_form}
      <h2>Vlyntro CRM events</h2><p>Vlyntro CRM sends signed events to <code>/v1/crm-events</code> on the agents hostname:
      <code>proposal.sent</code>, <code>proposal.accepted</code>, <code>invoice.paid</code>, <code>customer.lost</code>. The shared secret lives in the controller’s state directory.</p></details>'''


def search(query, servers, apps, customers):
    """Find servers, applications and customers by name, host, domain or contact. Plain substring match, case ignored."""
    needle = ' '.join(query.split()).casefold()
    hero = ('<section class="hero"><h1>Search</h1>'
            + (f'<p class="lede">Results for “{esc(query)}”.</p>' if needle else
               '<p class="lede">Find a server, an application or a customer by name, host, domain, address or contact.</p>') + '</section>')
    if not needle:
        return hero

    def hit(*values):
        return any(needle in str(value or '').casefold() for value in values)

    groups = []
    found = [row for row in servers if hit(row.get('host'), row.get('label'), row.get('provider'), row.get('location'),
                                           row.get('address'), row.get('purpose'))]
    if found:
        groups.append(('Servers', ''.join(
            f'<li><a href="/servers/{esc(row["host"])}"><strong>{esc(row["label"])}</strong>'
            f'<span>{esc(", ".join(filter(None, (row["host"], row.get("provider"), row.get("location")))))}</span></a>{status(row["presence"])}</li>'
            for row in found[:20])))
    found = [app for app in apps if hit(app.get('name'), app.get('company'), app.get('project'), app.get('server'),
                                        *(app.get('hostnames') or {}).values())]
    if found:
        groups.append(('Applications', ''.join(
            f'<li><a href="/applications/{esc(app["id"])}"><strong>{esc(app.get("name") or app["company"])}</strong>'
            f'<span>{esc(" · ".join(filter(None, (app.get("project"), next(iter((app.get("hostnames") or {}).values()), ""), app.get("server")))))}</span></a>'
            f'{status(app["status"])}</li>' for app in found[:20])))
    found = [row for row in customers if hit(row.get('company'), row.get('contact'), row.get('email'),
                                             *(host for item in row.get('instances', []) for host in item['hostnames'].values()))]
    if found:
        groups.append(('Customers', ''.join(
            f'<li><a href="/customers/{esc(row["id"])}"><strong>{esc(row["company"])}</strong>'
            f'<span>{esc(", ".join(filter(None, (row.get("contact"), row.get("email")))) or "No contact yet")}</span></a>{status(row["stage"])}</li>'
            for row in found[:20])))
    if not groups:
        return hero + empty('Nothing found', 'Try part of a name, a hostname, a domain or an email address.')
    return hero + ''.join(f'<section class="band"><h2>{label}</h2><ul class="plain-list">{items}</ul></section>' for label, items in groups)


def more():
    tabs = {href for _, href in TABS}
    links = ''.join(f'<li><a href="{href}">{esc(label)}</a></li>' for label, href in NAV if href not in tabs)
    return f'<section class="hero"><h1>More</h1></section><ul class="more-list">{links}</ul>'


def confirm(draft, token):
    preview = draft.get('preview') or {}
    extra = ''
    if preview.get('diff'):
        extra = f'<details open><summary>Change preview</summary><pre>{esc(preview["diff"])}</pre></details>'
    phrase = draft['phrase']
    descriptions = {'bootstrap': 'Connects once over SSH with the pinned host key, installs Docker, the agent, the proxy, firewall and SSH hardening, then removes the bootstrap key.',
                    'revoke': 'Rejects this server’s agent key from now on and cancels its pending commands. The machine keeps running.',
                    'remove-server': 'Removes this revoked server from Deploy, with its metrics and command history. The audit log keeps the record.',
                    'resources': 'Applies the limits and recreates the listed services.'}
    return f'''<section class="hero"><h1>Confirm: {esc(draft["action"])} {esc(draft["project"])}</h1>
      <p class="lede">{esc(descriptions.get(draft["action"], "Applies this action through the server’s agent."))}</p></section>
      <section class="panel">{extra}{form("confirm", token, {"id": draft["id"]}, phrase_field(phrase) + '<div class="actions">' + button("Confirm") + '<a class="button button-quiet" href="/">Cancel</a></div>', "/", "stack")}</section>'''
