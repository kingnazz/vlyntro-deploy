"""Server-rendered pages for Phase 5: adding servers, purchases, providers, spending, ownership and customer economics.

No JavaScript. Two-step forms use GET parameters to narrow the choices (provider, then region) so every page works
with plain links and forms.
"""
import providers
from charts import esc
from pages import button, empty, field, form, phrase_field, radios, select, status, when

CLASS_LABELS = {'production': 'Production', 'demo': 'Demo', 'development': 'Development', 'shared': 'Shared'}
ENVIRONMENT_LABELS = [('production', 'Production', 'A customer’s live CRM. Dedicated server recommended.'),
                      ('demo', 'Demo', 'Branded demos for prospects. No outbound email.'),
                      ('development', 'Development', 'Internal testing and staging.')]
PURCHASE_TONES = {'awaiting approval': 'warning', 'approved': 'progress', 'creating': 'progress', 'uncertain': 'critical',
                  'created': 'good', 'failed': 'critical', 'cancelled': 'neutral'}
PURCHASE_WORDS = {'awaiting approval': 'Needs approval', 'approved': 'Approved', 'creating': 'Creating', 'uncertain': 'Check needed',
                  'created': 'Created', 'failed': 'Failed', 'cancelled': 'Cancelled'}


def money(value, currency):
    if value in (None, ''):
        return '—'
    symbol = {'USD': '$', 'EUR': '€', 'GBP': '£'}.get(currency)
    return f'{symbol}{value}' if symbol else f'{value} {currency}'


def day(value):
    """2027-01-04 as 4 Jan 2027."""
    import datetime as dt
    try:
        parsed = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return value or '—'
    return f'{parsed.day} {parsed.strftime("%b %Y")}'


def relative_day(value):
    import datetime as dt
    try:
        days = (dt.date.fromisoformat(value) - dt.datetime.now(dt.timezone.utc).date()).days
    except (TypeError, ValueError):
        return value
    short = day(value).rsplit(' ', 1)[0]
    if days < 0:
        return f'was due {short}'
    return 'renews today' if days == 0 else f'renews in {days} day{"s" if days != 1 else ""} ({short})'


def purchase_status(word):
    tone = PURCHASE_TONES.get(word, 'neutral')
    return f'<span class="status status-{tone}"><span class="glyph" aria-hidden="true"></span>{esc(PURCHASE_WORDS.get(word, word))}</span>'


def customer_options(customers, blank='No customer'):
    return [('', blank)] + [(row['id'], row['company']) for row in customers.get('customers', [])]


# Servers: list header and the two ways to add one -----------------------------------------

def servers_intro(operator, provisions=None):
    actions = ''
    if operator:
        actions = ('<div class="actions"><a class="button button-primary" href="/servers/new">Add a server</a>'
                   '<a class="button button-quiet" href="/resources">Capacity and limits</a></div>')
    pending = [row for row in (provisions or {}).get('provisions', []) if row['status'] in ('awaiting approval', 'uncertain', 'creating', 'approved')]
    purchases = ''
    if pending:
        items = ''.join(f'<li><a href="/servers/purchases/{esc(row["id"])}"><strong>{esc(row["label"])}</strong>'
                        f'<span>{esc(row["plan"])} · {esc(money(row["price"], row["currency"]))} a month</span></a>{purchase_status(row["status"])}</li>'
                        for row in pending)
        purchases = (f'<section class="band"><h2>Purchases in progress</h2><ul class="plain-list">{items}</ul></section>'
                     '<h2 class="list-head">All servers</h2>')
    return (f'<section class="hero"><h1>Servers</h1><p class="lede">Every server reports through its own agent. '
            f'Nothing connects to them from outside.</p>{actions}</section>{purchases}')


def add_server(providers_data, operator):
    if not operator:
        return empty('Operators only', 'Ask an operator to add servers.')
    creating = [row for row in providers_data.get('connections', []) if 'create' in row['supports'] and row['status'] == 'connected']
    buy = (f'<a class="choice-card" href="/servers/new/buy"><strong>Buy a new server</strong><span>Choose a plan from '
           f'{esc(", ".join(sorted({row["title"] for row in creating})))}. Deploy sets it up after you approve the cost.</span></a>'
           if creating else
           '<div class="choice-card is-disabled"><strong>Buy a new server</strong><span>Connect Hetzner Cloud or DigitalOcean '
           'under <a href="/settings#providers" class="text-link">Settings</a> first.</span></div>')
    return f'''<section class="hero"><p class="crumb"><a href="/servers">Servers</a></p><h1>Add a server</h1>
      <p class="lede">Either way, Deploy sets the server up for you and keeps no login to it afterwards.</p></section>
      <div class="choices-grid">{buy}
      <a class="choice-card" href="/servers/new/existing"><strong>Connect a server you already have</strong>
      <span>Any Ubuntu VPS, including SSD Nodes. You paste a one-time key when you order or in the provider’s console.</span></a></div>'''


def existing_server(token, operator, values=None):
    if not operator:
        return empty('Operators only', 'Ask an operator to add servers.')
    value = (values or {}).get
    controls = f'''<div class="grid-2">{field('Name', 'label', value('label', ''), required=True, hint='For example: Northwind production')}
      {field('Server ID', 'host', value('host', ''), hint='Lowercase letters, digits and hyphens, for example northwind-prod', required=True, ident=True, attrs='maxlength="63"')}</div>
      <div class="grid-2">{select('Provider', 'provider', [('SSD Nodes', 'SSD Nodes'), ('Hetzner', 'Hetzner'), ('DigitalOcean', 'DigitalOcean'), ('Other', 'Other')], value('provider', ''))}
      {field('Location', 'location', value('location', ''), hint='For example Seattle')}</div>
      <div class="grid-2">{select('Environment', 'environment', [('production', 'Production'), ('staging', 'Demo'), ('development', 'Development'), ('isolated', 'Isolated test')], value('environment', ''))}
      {field('Public IP address', 'address', value('address', ''), hint='Add it later if the provider has not sent it yet', ident=True, attrs='inputmode="decimal"')}</div>
      {field('Purpose', 'purpose', value('purpose', ''), hint='For example: dedicated CRM for Northwind Glass')}
      <div class="actions">{button('Continue')}</div>'''
    return f'''<section class="hero"><p class="crumb"><a href="/servers/new">Add a server</a></p><h1>Connect an existing server</h1>
      <p class="lede">Registering grants nothing by itself. The next page gives you a one-time key and walks you through the setup.</p></section>
      <section class="panel">{form("register", token, {}, controls, "/servers/new/existing", "stack")}</section>'''


def buy_server(providers_data, provisions_data, customers, query, token, values=None):
    """Step 1: provider and region (GET). Step 2: plan, image, name, environment, customer (POST quote)."""
    value = (values or {}).get
    connections = [row for row in providers_data.get('connections', []) if 'create' in row['supports'] and row['status'] == 'connected']
    if not connections:
        return empty('No provider connected', 'Connect Hetzner Cloud or DigitalOcean under Settings to buy servers from here.',
                     '<a class="button button-primary" href="/settings#providers">Open settings</a>')
    chosen = next((row for row in connections if row['id'] == (value('connection') or query.get('connection', [''])[0])), connections[0])
    catalog = chosen.get('catalog') or {}
    regions = catalog.get('regions', [])
    region = value('region') or query.get('region', [''])[0]
    region = region if any(item['id'] == region for item in regions) else (regions[0]['id'] if regions else '')
    limits = provisions_data.get('spending', {})
    currency = catalog.get('currency', '')
    committed = provisions_data.get('committed', {}).get(currency, '0.00')
    fixes = []
    if limits.get('purchasing') != 'enabled':
        fixes.append('turn on purchasing')
    if float(limits.get('monthly_limit') or 0) <= 0:
        fixes.append('set a monthly limit')
    notice = ''
    if not limits.get('environment_allows'):
        notice = '<div class="notice notice-warning" role="status"><p>Buying servers is switched off for this installation of Deploy. Whoever runs Deploy can turn it on. You can still prepare a quote.</p></div>'
    elif fixes:
        notice = (f'<div class="notice notice-warning" role="status"><p>Before you can approve: {esc(" and ".join(fixes))} in '
                  f'<a href="/settings" class="text-link">Settings</a>. You can still prepare a quote.</p></div>')
    switcher = ''
    if len(connections) > 1 or len(regions) > 1:
        switcher = (f'<form class="inline-form filter-form" method="get" action="/servers/new/buy">'
                    + (select('Provider', 'connection', [(row['id'], f'{row["title"]} · {row["label"]}') for row in connections], chosen['id'])
                       if len(connections) > 1 else f'<input type="hidden" name="connection" value="{esc(chosen["id"])}">')
                    + select('Region', 'region', [(item['id'], item['name']) for item in regions], region)
                    + button('Change region', 'quiet') + '</form><p class="muted">Change the region before filling in the details.</p>')
    plans = [plan for plan in catalog.get('plans', []) if region in plan.get('prices', {})]
    plans.sort(key=lambda plan: float(plan['prices'][region]))
    picked = value('plan') or (plans[0]['id'] if plans else '')
    plan_options = ''.join(
        f'''<label class="plan-option"><input type="radio" name="plan" value="{esc(plan["id"])}"{" checked" if plan["id"] == picked else ""} required>
          <span class="plan-body"><strong>{esc(plan.get("cpus") or "?")} vCPU, {esc(plan.get("memory_gb") or "?")} GB memory</strong><span>{esc(plan.get("disk_gb") or "?")} GB disk · {esc(plan["id"])}</span></span>
          <span class="plan-price">{esc(money(plan["prices"][region], currency))}<small>/month</small></span></label>'''
        for plan in plans)
    images = [(item['id'], item['name']) for item in catalog.get('images', [])]
    if not plans:
        body = empty('No plans in this region', 'Choose another region or refresh the catalog under Settings.', level=2)
    else:
        controls = (f'<input type="hidden" name="region" value="{esc(region)}">'
                    f'<fieldset class="plans"><legend>Plan</legend>{plan_options}</fieldset>'
                    + '<div class="grid-2">' + field('Name', 'label', value('label', ''), required=True, hint='For example: Northwind production')
                    + field('Server ID', 'host', value('host', ''), required=True, ident=True, hint=f'Short name, also used at {chosen["title"]}, for example northwind-prod', attrs='maxlength="63"') + '</div>'
                    + '<div class="grid-2">' + select('Operating system', 'image', images, value('image', images[0][0] if images else ''))
                    + select('Customer', 'customer', customer_options(customers, 'Vlyntro (shared)'), value('customer', query.get('customer', [''])[0])) + '</div>'
                    + radios('Use', 'environment', ENVIRONMENT_LABELS, value('environment', 'production'))
                    + f'<p class="muted">Committed through Deploy: {esc(money(committed, currency))} of {esc(money(limits.get("monthly_limit"), currency))} a month.</p>'
                    + f'<div class="actions">{button("Review cost")}</div>')
        body = f'<section class="panel">{form("provision-quote", token, {"connection": chosen["id"]}, controls, "/servers/new/buy", "stack")}</section>'
    fetched = f'Prices from {esc(chosen["title"])}, checked {esc(when(chosen.get("catalog_at")))}.'
    return f'''<section class="hero"><p class="crumb"><a href="/servers/new">Add a server</a></p><h1>Buy a new server</h1>
      <p class="lede">Nothing is bought until you approve the monthly cost on the next page. {fetched}</p></section>
      {notice}{switcher}{body}'''


def purchase(row, provisions_data, token, operator, providers_data=None):
    limits = provisions_data.get('spending', {})
    catalog = next((item.get('catalog') or {} for item in (providers_data or {}).get('connections', []) if item['id'] == row['connection']), {})
    name = lambda kind, value: next((item['name'] for item in catalog.get(kind, []) if item['id'] == value), value)
    facts = [('Status', purchase_status(row['status'])), ('Plan', esc(row['plan'])), ('Region', esc(name('regions', row['region']))),
             ('Operating system', esc(name('images', row['image']))), ('Use', esc(CLASS_LABELS.get(row['environment'], row['environment']))),
             ('Monthly cost', esc(money(row['price'], row['currency']))), ('Server ID', f'<code>{esc(row["host"])}</code>'),
             ('Requested', esc(when(row['created'])))]
    if row.get('approved_at'):
        facts.append(('Approved', esc(when(row['approved_at']))))
    if row.get('address'):
        facts.append(('Address', f'<code>{esc(row["address"])}</code>'))
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    action = ''
    cost = money(row['price'], row['currency'])
    if operator and row['status'] == 'awaiting approval':
        ready = limits.get('purchasing') == 'enabled' and limits.get('environment_allows')
        approve = form('provision-approve', token, {'provision': row['id']},
                       phrase_field(row['phrase'], 'approve this monthly cost')
                       + f'<div class="actions">{button("Approve and buy")}</div>', f'/servers/purchases/{row["id"]}', 'stack')
        why = ('<p>Purchasing is turned off.</p><div class="actions"><a class="button button-primary" href="/settings">Open spending settings</a></div>'
               if limits.get('environment_allows') else '<p>Buying servers is switched off for this installation of Deploy. Whoever runs Deploy can turn it on.</p>')
        action = (f'<section class="panel panel-accent"><h2>Approve {esc(cost)} a month</h2><p>Deploy asks {esc(providers.TITLES.get(row["provider"], row["provider"]))} '
                  'for this server once. It re-checks the price and your limits just before buying, and never buys a second server for this request.</p>'
                  + (approve if ready else why)
                  + form('provision-cancel', token, {'provision': row['id']}, button('Cancel request', 'quiet'), f'/servers/purchases/{row["id"]}')
                  + '</section>')
    elif operator and row['status'] == 'uncertain':
        action = ('<section class="panel panel-accent"><h2>Check with the provider</h2><p>The request was sent but no answer came back, so the '
                  'server may exist. Deploy will not buy again on its own. Checking looks for this request’s marker: a server it finds is '
                  'adopted; if there is none, the request is closed and you can quote again.</p>'
                  + form('provision-check', token, {'provision': row['id']}, button('Check with provider'), f'/servers/purchases/{row["id"]}') + '</section>')
    elif operator and row['status'] == 'created' and not row.get('address'):
        action = ('<section class="panel"><h2>Waiting for the address</h2><p>The server exists but had no public address yet.</p>'
                  + form('provision-check', token, {'provision': row['id']}, button('Check again', 'secondary'), f'/servers/purchases/{row["id"]}') + '</section>')
    elif row['status'] == 'created':
        action = (f'<section class="panel"><h2>Next: set it up</h2><p>The host key was fixed before the server booted, so there is nothing to '
                  f'compare. Review the setup on the server page.</p><a class="button button-primary" href="/servers/{esc(row["host"])}">Open server</a></section>')
    detail = f'<p class="muted">{esc(row["detail"])}</p>' if row.get('detail') else ''
    title = f'Buy {row["label"]}' if row['status'] in ('awaiting approval', 'approved', 'creating', 'uncertain', 'cancelled') else row['label']
    return f'''<section class="hero"><p class="crumb"><a href="/servers">Servers</a></p><h1>{esc(title)}</h1>{detail}</section>
      <section class="panel"><dl class="facts">{dl}</dl></section>{action}'''


# Server detail additions ----------------------------------------------------------------

def server_management(item, customers, providers_data, token, operator, back=None):
    """Ownership, cost, provider link, maintenance and power for one server."""
    if not item:
        return ''
    owner = ('Vlyntro' if item['owner'] == 'vlyntro' else
             next((row['company'] for row in customers.get('customers', []) if row['id'] == item['customer']), 'A customer'))
    facts = [('Owner', esc(owner)), ('Use', esc(CLASS_LABELS.get(item['class'], item['class']))),
             ('Monthly cost', esc(money(item['monthly_cost'], item['currency']))), ('Renews', esc(day(item['renewal']))),
             ('Provider', esc(item['provider']))]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in facts)
    maintenance = (f'<div class="notice notice-warning" role="status"><p>In maintenance. No new demos, promotions or deployments go here.</p></div>'
                   if item['maintenance'] else '')
    if not operator:
        return f'<section class="panel" id="manage"><h2>Ownership and cost</h2>{maintenance}<dl class="facts">{dl}</dl></section>'
    back = back or f'/servers/{item["host"]}'
    edit = form('server-profile', token, {'host': item['host']},
                '<div class="grid-2">' + select('Owner', 'owner', [('vlyntro', 'Vlyntro'), ('customer', 'Customer')], item['owner'])
                + select('Customer', 'customer', customer_options(customers), item['customer']) + '</div>'
                + '<div class="grid-2">' + select('Use', 'class', list(CLASS_LABELS.items()), item['class'])
                + field('Renewal date', 'renewal', item['renewal'], 'date') + '</div>'
                + '<div class="grid-2">' + field('Monthly cost', 'monthly_cost', item['monthly_cost'], attrs='inputmode="decimal"')
                + field('Currency', 'currency', item['currency'] or 'USD', ident=True, attrs='maxlength="3"') + '</div>'
                + f'<div class="actions">{button("Save", "secondary")}</div>', back, 'stack')
    linkable = [(f'{row["id"]}|{server["id"]}', f'{row["title"]}: {server["name"]}')
                for row in providers_data.get('connections', []) for server in row.get('discovered', [])]
    link = ''
    if not item.get('remote_id') and linkable:
        link = ('<details><summary>Link to the provider</summary><p>Linking reads the renewal date and allows reboots through the provider.</p>'
                + ''.join(form('server-link', token, {'host': item['host'], 'connection': value.split('|')[0], 'remote_id': value.split('|')[1]},
                               f'<span>{esc(label)}</span>' + button('Link', 'quiet'), back, 'inline-form compact') for value, label in linkable[:20])
                + '</details>')
    toggle = (form('server-maintenance', token, {'host': item['host'], 'state': 'off'}, button('End maintenance', 'secondary'), back)
              if item['maintenance'] else
              '<details><summary>Start maintenance</summary>' + form('server-maintenance', token, {'host': item['host'], 'state': 'on'},
                   field('Reason', 'reason', required=True, hint='For example: provider maintenance window on Friday')
                   + button('Start maintenance', 'quiet'), back, 'stack') + '</details>')
    power = ''
    if item.get('power'):
        blocked = item['production'] and not item['maintenance']
        power = ('<h3>Power</h3>' + (f'<p class="muted">Production runs here ({esc(", ".join(item["production"]))}). Start maintenance first.</p>' if blocked else
                                     '<div class="actions">' + ''.join(
                                         form('review', token, {'server': 'controller', 'project': item['host'], 'action': action}, button(label, 'quiet'), back)
                                         for action, label in (('reboot', 'Reboot'), ('power-off', 'Power off'), ('power-on', 'Power on'))) + '</div>'))
    return f'''<section class="panel" id="manage"><h2>Ownership and cost</h2>{maintenance}<dl class="facts">{dl}</dl>
      <details><summary>Edit</summary>{edit}</details>{link}<h3>Maintenance: {"on" if item["maintenance"] else "off"}</h3>{toggle}{power}</section>'''


def server_removal(server, apps, token, back):
    """Revoke, then remove from Deploy. Each step goes through the typed confirmation page."""
    live = [app for app in apps if app['status'] not in ('deleted', 'retired', 'replaced')]
    names = ', '.join(app['project'] for app in live[:5]) + ('…' if len(live) > 5 else '')
    if server['status'] == 'enrolled':
        warning = (f'<p><strong>Applications still run here:</strong> {esc(names)}. They keep running after you revoke, but '
                   'Deploy can no longer manage, update or back them up. Delete or move them first.</p>' if live else '')
        step = ('<p>Step 1 of 2. Revoking rejects this server’s agent key from now on and cancels its pending commands. '
                'The server itself keeps running and nothing on it is deleted.</p>' + warning
                + form('review', token, {'server': 'controller', 'project': server['host'], 'action': 'revoke'},
                       button('Revoke this server', 'danger'), back))
    else:
        step = ('<p>Step 2 of 2. The agent is revoked. Removing deletes the server from Deploy with its metrics and command '
                'history. The audit log keeps the record.</p>'
                + (f'<p><strong>Delete these applications first:</strong> {esc(names)}.</p>' if live else
                   form('review', token, {'server': 'controller', 'project': server['host'], 'action': 'remove-server'},
                        button('Remove from Deploy', 'danger'), back)))
    return (f'<section class="panel" id="remove"><h2>Remove this server</h2>{step}'
            '<p class="muted">This does not delete the machine at your provider. Cancel or delete it there, or reuse it by '
            'enrolling it again.</p></section>')


# Settings: providers and spending -----------------------------------------------------------

def provider_settings(providers_data, provisions_data, token, operator):
    rows = []
    for row in providers_data.get('connections', []):
        found = len(row.get('discovered', []))
        what = ('Buy servers, reboot' if 'create' in row['supports'] else 'Existing servers, renewals, reboot')
        controls = ''
        if operator:
            controls = (form('provider-refresh', token, {'connection': row['id']}, button('Refresh', 'quiet'), '/settings')
                        + f'<details><summary>Disconnect</summary>'
                        + form('provider-disconnect', token, {'connection': row['id']},
                               phrase_field(f'DISCONNECT {row["label"]}', 'remove the stored token') + button('Disconnect', 'secondary'),
                               '/settings', 'stack') + '</details>')
        rows.append(f'''<li class="connection"><div><strong>{esc(row["label"])}</strong><span class="muted">{esc(row["title"])} · {esc(what)} ·
          {found} server{"s" if found != 1 else ""} · checked {esc(when(row["checked"]))}</span>
          {f'<p class="muted">{esc(row["detail"])}</p>' if row["status"] != "connected" else ""}</div>{status("online" if row["status"] == "connected" else "failed", row["status"].capitalize())}
          <div class="connection-actions">{controls}</div></li>''')
    connect = ''
    if operator:
        connect = form('provider-connect', token, {},
                       '<div class="grid-2">' + select('Provider', 'provider', [(item['key'], item['title']) for item in providers_data.get('providers', [])])
                       + field('Name', 'label', hint='For example: Hetzner main project') + '</div>'
                       + field('API token', 'token', kind='password', required=True, ident=True,
                               hint='Stored encrypted on the controller and never shown again. Use a token limited to one project.',
                               attrs='autocomplete="off"')
                       + f'<div class="actions">{button("Connect", "secondary")}</div>', '/settings', 'stack')
    listing = f'<ul class="connections">{"".join(rows)}</ul>' if rows else '<p class="muted">No providers connected. Servers can still be added by hand.</p>'
    return f'''<section class="band" id="providers"><h2>Providers</h2>
      <p>Hetzner Cloud and DigitalOcean can buy servers. SSD Nodes’ API covers existing servers only: their status, renewal date and reboots.</p>
      {listing}{f'<details><summary>Connect a provider</summary>{connect}</details>' if connect else ''}</section>'''


def spending_settings(provisions_data, token, operator):
    limits = provisions_data.get('spending', {})
    committed = ', '.join(money(value, currency) for currency, value in provisions_data.get('committed', {}).items()) or 'nothing yet'
    state = 'On' if limits.get('purchasing') == 'enabled' else 'Off'
    if not limits.get('environment_allows'):
        return ('<section class="band" id="spending"><h2>Spending</h2><p>Buying servers is turned off on this installation. '
                f'Committed through Deploy: {esc(committed)} a month.</p></section>')
    environment = ''
    controls = ''
    if operator:
        turning_on = limits.get('purchasing') != 'enabled'
        controls = form('spending-settings', token, {},
                        '<div class="grid-2">' + field('Monthly limit', 'monthly_limit', limits.get('monthly_limit', '0.00'), attrs='inputmode="decimal"',
                                                       hint='Total committed spend per currency')
                        + field('Per-server limit', 'server_limit', limits.get('server_limit', '0.00'), attrs='inputmode="decimal"') + '</div>'
                        + select('Purchasing', 'purchasing', [('disabled', 'Off'), ('enabled', 'On')], limits.get('purchasing', 'disabled'))
                        + (field('To turn purchasing on, type ENABLE PURCHASES', 'confirmation', ident=True, attrs='autocomplete="off"') if turning_on else '')
                        + f'<div class="actions">{button("Save", "secondary")}</div>', '/settings', 'stack')
    return f'''<section class="band" id="spending"><h2>Spending</h2>
      <p>Purchasing is <strong>{state}</strong>. Committed through Deploy: {esc(committed)} a month. Every purchase still needs its own approval.</p>
      {environment}{controls}</section>'''


# Customers: hosting economics -----------------------------------------------------------------

def economics_summary(infrastructure):
    totals = (infrastructure.get('economics') or {}).get('totals', {})
    if not totals:
        return ''
    cells = ''.join(f'''<div class="figure"><span class="figure-label">Revenue</span><strong>{esc(money(value["revenue"], currency))}</strong></div>
        <div class="figure"><span class="figure-label">Hosting cost</span><strong>{esc(money(value["cost"], currency))}</strong></div>
        <div class="figure"><span class="figure-label">Estimated margin</span><strong>{esc(money(value["margin"], currency))}</strong></div>'''
                    for currency, value in sorted(totals.items()))
    return f'<section class="band"><h2>Monthly hosting</h2><div class="figures">{cells}</div><p class="muted">Estimates: shared servers are split evenly between the customers on them.</p></section>'


def customer_hosting(infrastructure, customer_id, token, operator, back=None):
    entry = next((item for item in (infrastructure.get('economics') or {}).get('customers', []) if item['id'] == customer_id), None)
    if not operator or entry is None:
        return ''
    servers = ''.join(f'<li><a class="text-link" href="/servers/{esc(item["host"])}">{esc(item["host"])}</a> '
                      f'<span class="muted">{"dedicated" if item["dedicated"] else "shared"}, {esc(money(item["share"], item["currency"]))}</span></li>'
                      for item in entry['servers'])
    cost = ', '.join(money(value, currency) for currency, value in entry['costs'].items()) or '—'
    margin = (money(entry['margin'], entry['currency']) if entry['margin'] is not None else
              'Not comparable: costs are in another currency' if entry['mixed'] else '—')
    facts = [('Revenue', money(entry['revenue'], entry['currency']) if entry['revenue'] else 'Not set'), ('Hosting cost', cost),
             ('Estimated margin', margin), ('Renews', day(entry['renewal']))]
    dl = ''.join(f'<div><dt>{label}</dt><dd>{esc(value)}</dd></div>' for label, value in facts)
    edit = form('customer-account', token, {'customer': customer_id},
                '<div class="grid-2">' + field('Monthly revenue', 'monthly_revenue', entry['revenue'], attrs='inputmode="decimal"')
                + field('Currency', 'currency', entry['currency'] or 'USD', ident=True, attrs='maxlength="3"') + '</div>'
                + field('Renewal date', 'renewal', entry['renewal'], 'date') + f'<div class="actions">{button("Save", "secondary")}</div>',
                back or f'/customers/{customer_id}', 'stack')
    dedicated = any(item['dedicated'] for item in entry['servers'])
    move = ('' if dedicated or entry['stage'] not in ('won', 'paid', 'onboarding', 'live') else
            f'<p>Ready for a dedicated server? <a class="text-link" href="/servers/new/buy?customer={esc(customer_id)}">Buy one for this customer</a>, '
            'then promote their CRM to it.</p>')
    if not entry['revenue'] and not entry['servers']:
        dl_html = '<p class="muted">No revenue or hosting recorded yet.</p>'
    else:
        dl_html = f'<dl class="facts">{dl}</dl>'
    return f'''<section class="band" id="hosting"><h2>Hosting</h2>{dl_html}
      {f'<ul class="plain-list">{servers}</ul>' if servers else ''}{move}<details><summary>Edit revenue</summary>{edit}</details></section>'''


def renewals_list(infrastructure):
    due = infrastructure.get('renewals', [])
    if not due:
        return ''
    labels = {item['host']: item['label'] for item in infrastructure.get('servers', [])}
    rows = ''.join(f'<li><span>{esc(labels.get(item["subject"], item["subject"]) if item["kind"] == "server" else item["subject"])}</span>'
                   f'<span class="{"overdue" if item["overdue"] else "muted"}">{esc(relative_day(item["date"]))}</span></li>' for item in due[:8])
    return f'<section class="band"><h2>Renewals in the next 60 days</h2><ul class="activity">{rows}</ul></section>'


def attention_items(provisions_data, infrastructure, providers_data=None):
    """Extra overview items: purchases waiting on the operator and overdue renewals."""
    regions = {(row['id'], item['id']): item['name'] for row in (providers_data or {}).get('connections', [])
               for item in (row.get('catalog') or {}).get('regions', [])}
    labels = {item['host']: item['label'] for item in infrastructure.get('servers', [])}
    items = []
    for row in provisions_data.get('provisions', []):
        link = f'/servers/purchases/{row["id"]}'
        if row['status'] == 'uncertain':
            items.append(('critical', f'Check whether {row["label"]} was bought', 'The provider did not answer. Deploy will not buy again on its own.',
                          link, 'Check purchase'))
        elif row['status'] == 'awaiting approval':
            items.append(('action', f'Approve {money(row["price"], row["currency"])} a month for {row["label"]}', f'{row["plan"]} in {regions.get((row["connection"], row["region"]), row["region"])}.',
                          link, 'Review cost'))
    for item in infrastructure.get('renewals', []):
        if item['overdue']:
            items.append(('warning', f'{labels.get(item["subject"], item["subject"])} renewal date has passed', f'Renewal was due {item["date"]}.',
                          f'/servers/{item["subject"]}' if item['kind'] == 'server' else f'/customers/{item.get("customer", "")}', 'Open'))
    return items


ACTIVITY_WORDS = {'provision': 'Installed', 'enroll': 'Connected', 'register': 'Added server', 'bootstrap': 'Set up',
                  'go-live': 'Went live', 'upgrade': 'Updated', 'configure': 'Changed settings for', 'health-check': 'Checked',
                  'dns-check': 'Checked DNS for', 'suspend': 'Paused', 'resume': 'Resumed', 'purchase': 'Purchase of',
                  'backup-offsite': 'Backed up', 'restore-test': 'Tested a restore of', 'restore-offsite': 'Restored'}


def sentence(row, names):
    """One readable line: who changed what, without repeating the event in the action."""
    subject = names.get(row['project'], row['project'])
    if len(subject) == 16 and all(c in '0123456789abcdef' for c in subject):
        subject = 'a connection'
    action, event = row['action'], row['event']
    if action in ACTIVITY_WORDS and event in ('succeeded', 'queued', 'running', 'dispatched'):
        verb = ACTIVITY_WORDS[action]
        return f'{verb} {subject}' + ('' if event == 'succeeded' else f' ({event})')
    if event.lower() in action.lower() or action.lower() in event.lower():
        return f'{event.capitalize()}: {subject}'
    return f'{action.capitalize()} {subject}: {event}'


def activity(audit_data, customers_data):
    import pages
    names = {row['id']: row['company'] for row in (customers_data or {}).get('customers', [])}
    rows = ''.join(f'<li><span class="activity-what">{esc(sentence(row, names))} '
                   f'{" <span class=muted>by " + esc(row["actor"]) + "</span>" if row.get("actor") else ""}</span>'
                   f'<span class="activity-when">{esc(when(row["at"]))}</span></li>' for row in audit_data.get('entries', [])[:60])
    table = pages.audit(audit_data, customers_data)
    record = table[table.index('<div class="scroll">'):]
    chain = table[table.index('<p><span class="status'):table.index('</p></section>') + 4] if '<p><span class="status' in table else ''
    return (f'<section class="hero"><h1>Activity</h1><p class="lede">Everything people and Deploy have changed, newest first.</p></section>'
            f'<ul class="activity">{rows or "<li>No activity yet.</li>"}</ul>'
            f'<details class="band"><summary>Full record</summary>{chain}{record}</details>')

