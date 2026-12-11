"""Multi-page dashboard routing for fleet mode. Pages read controller views; forms call operator routes."""
import re
import urllib.parse

import pages
import pages_apps
import pages_releases
import pages_infra
from control import ControlError

PATH = re.compile(r'/(?:[a-z-]+(?:/[A-Za-z0-9_.-]{1,64}){0,3})?')
SIMPLE = {'/': 'overview', '/customers': 'customers', '/customers/new-demo': 'new-demo', '/servers': 'servers',
          '/applications': 'applications', '/resources': 'resources', '/deployments': 'deployments', '/backups': 'backups',
          '/alerts': 'alerts', '/audit': 'activity', '/activity': 'activity', '/settings': 'settings', '/more': 'more',
          '/servers/new': 'add-server', '/servers/new/buy': 'buy-server', '/servers/new/existing': 'existing-server',
          '/applications/new': 'new-app', '/search': 'search'}
# Fields never echoed back into a re-rendered form after an error.
SECRET_FIELDS = ('confirmation', 'csrf', 'supply.')
# route: (allowed exact fields, allowed field prefixes, maximum body bytes)
FORMS = {
    'review': ({'server', 'project', 'action'}, set(), 4096),
    'confirm': ({'id', 'confirmation'}, set(), 4096),
    'acknowledge': ({'id'}, set(), 4096),
    'register': ({'host', 'label', 'environment', 'hostname', 'address', 'provider', 'location', 'purpose'}, set(), 4096),
    'server-update': ({'host', 'address', 'hostname', 'label', 'provider', 'location', 'purpose'}, set(), 4096),
    'enroll-code': ({'server'}, set(), 4096),
    'template-register': ({'manifest'}, set(), 160 * 1024),
    'customer-create': ({'company', 'contact', 'email', 'crm_ref', 'notes'}, set(), 4096),
    'customer-stage': ({'customer', 'stage', 'reason'}, set(), 4096),
    'demo-create': ({'customer', 'company', 'contact', 'email', 'crm_ref', 'template', 'version', 'slug', 'server', 'days',
                     'gate', 'sample_data', 'login_email'}, {'branding.', 'module.'}, 16 * 1024),
    'reveal': ({'instance'}, set(), 4096),
    'demo-extend': ({'instance', 'days'}, set(), 4096),
    'demo-suspend': ({'instance'}, set(), 4096),
    'demo-resume': ({'instance'}, set(), 4096),
    'login-rotate': ({'instance'}, set(), 4096),
    'lifecycle-setting': ({'key', 'value'}, set(), 4096),
    'recovery-key': ({'public_key'}, set(), 4096),
    'promotion-start': ({'instance', 'server', 'mode', 'owner_email', 'override'}, set(), 4096),
    'promotion-select': ({'plan', 'confirm'}, {'scope.'}, 4096),
    'promotion-domain': ({'plan', 'dns_override'}, {'host.'}, 4096),
    'promotion-approve': ({'plan', 'confirmation'}, {'supply.'}, 16 * 1024),
    'promotion-retry': ({'plan'}, set(), 4096),
    'promotion-rollback': ({'plan', 'confirmation'}, set(), 4096),
    'onboard-begin': ({'server'}, set(), 4096),
    'onboard-scan': ({'server', 'port'}, set(), 4096),
    'onboard-trust': ({'server', 'fingerprint'}, set(), 4096),
    'onboard-discard': ({'server', 'confirmation'}, set(), 4096),
    'onboard-settings': ({'root', 'archive_image', 'caddy_image', 'acme_email', 'controller_url', 'registries', 'tls', 'steps'}, set(), 4096),
    'budget': ({'name', 'memory'}, set(), 4096),
    'remote-logs': ({'server', 'project', 'service'}, set(), 4096),
    'backup-settings': ({'servers_url', 'maintenance_url', 'registrar_url', 'restic_image', 'network', 'webhook_url', 'secondary',
                         'secondary_access_key', 'secondary_secret_key', 'every_hours', 'verify_days', 'keep_last', 'keep_daily',
                         'keep_weekly', 'keep_monthly'}, set(), 8192),
    'backup-now': ({'server', 'project'}, set(), 4096),
    'backup-test': ({'server', 'project', 'snapshot'}, set(), 4096),
    'backup-restore': ({'server', 'project', 'snapshot', 'confirmation'}, set(), 4096),
    'backup-protect': ({'server', 'project'}, set(), 4096),
    'backup-policy': ({'server', 'project', 'every_hours', 'verify_days', 'keep_last', 'keep_daily', 'keep_weekly', 'keep_monthly',
                       'paused'}, set(), 4096),
    'backup-recover': ({'instance', 'target', 'snapshot', 'confirmation'}, set(), 4096),
    'controller-backup-now': (set(), set(), 4096),
    'controller-backup-reveal': (set(), set(), 4096),
    'provider-connect': ({'provider', 'label', 'token'}, set(), 4096),
    'provider-refresh': ({'connection'}, set(), 4096),
    'provider-disconnect': ({'connection', 'confirmation'}, set(), 4096),
    'spending-settings': ({'monthly_limit', 'server_limit', 'purchasing', 'confirmation'}, set(), 4096),
    'provision-quote': ({'connection', 'host', 'label', 'region', 'plan', 'image', 'environment', 'customer'}, set(), 4096),
    'provision-approve': ({'provision', 'confirmation'}, set(), 4096),
    'provision-cancel': ({'provision'}, set(), 4096),
    'provision-check': ({'provision'}, set(), 4096),
    'server-profile': ({'host', 'owner', 'customer', 'class', 'monthly_cost', 'currency', 'renewal', 'notes'}, set(), 4096),
    'server-maintenance': ({'host', 'state', 'reason'}, set(), 4096),
    'server-link': ({'host', 'connection', 'remote_id'}, set(), 4096),
    'customer-account': ({'customer', 'monthly_revenue', 'currency', 'renewal'}, set(), 4096),
    'source-connect': ({'owner', 'repo', 'ref', 'path', 'token'}, set(), 4096),
    'source-refresh': ({'source'}, set(), 4096),
    'zone-connect': ({'zone', 'token'}, set(), 4096),
    'app-deploy': ({'template', 'version', 'slug', 'customer', 'environment', 'server', 'domain', 'dns', 'size', 'backups',
                    'login_email'}, {'branding.', 'module.'}, 16 * 1024),
    'app-secrets': ({'instance', 'remove'}, {'secret.'}, 64 * 1024),
    'app-update': ({'instance', 'version'}, set(), 4096),
    'app-rollback': ({'instance', 'confirmation'}, set(), 4096),
    'app-clone': ({'instance', 'slug', 'domain'}, set(), 4096),
    'app-archive': ({'instance', 'confirmation'}, set(), 4096),
    'app-unarchive': ({'instance'}, set(), 4096),
    'app-delete': ({'instance', 'confirmation'}, set(), 4096),
    'app-health': ({'instance'}, set(), 4096),
    'app-db-rotate': ({'instance', 'confirmation'}, set(), 4096),
    'app-go-live': ({'instance', 'confirmation'}, set(), 4096),
    'repository-review': ({'owner', 'repo', 'branch', 'root', 'token', 'instance'}, set(), 4096),
    'repository-deploy': ({'review', 'slug', 'server', 'domain', 'size'}, set(), 4096),
    'repository-update': ({'review', 'instance', 'confirmation'}, set(), 4096),
    'release-promote': ({'instance', 'server', 'slug', 'domain', 'size', 'target', 'confirmation'}, {'env.'}, 64 * 1024),
    'release-rollback': ({'instance', 'confirmation', 'mode'}, set(), 4096),
    'release-resolve': ({'release', 'confirmation', 'note'}, set(), 4096),
    'github-connect': ({'app_id', 'account', 'private_key'}, set(), 16 * 1024),
    'github-disconnect': ({'confirmation'}, set(), 4096),
    'github-refresh': (set(), set(), 4096),
    'github-inspect': ({'repository', 'branch', 'workflow'}, set(), 4096),
    'github-approve': ({'draft', 'framework', 'job', 'runner', 'image', 'confirmation', 'template'}, set(), 4096),
    'github-revoke': ({'repository', 'confirmation'}, set(), 4096),
    'github-scan': ({'repository'}, set(), 4096),
    'github-suggest': ({'repository'}, set(), 4096),
    'github-ai-key': ({'api_key'}, set(), 4096),
    'github-ai-remove': ({'confirmation'}, set(), 4096),
    'github-manifest-start': ({'name'}, set(), 4096),
    'github-manifest-finish': (set(), set(), 4096),
    'github-manifest-cancel': (set(), set(), 4096),
}
SECRET_FIELDS = SECRET_FIELDS + ('secondary_secret_key', 'secondary_access_key', 'token', 'secret.', 'private_key', 'api_key', 'env.')


def allowed(route, fields):
    exact, prefixes, _ = FORMS[route]
    return all(key in exact or any(key.startswith(prefix) and len(key) <= 80 for prefix in prefixes) for key in fields)


def view(handler, route, **fields):
    return handler.control(route, **fields)


def page(handler, path, query, values=None):
    """Return (title, active nav, body, refresh) for a GET path, or None for 404.

    values are the fields of a form that just failed, so the page can show them again."""
    values = {key: value for key, value in (values or {}).items() if not key.startswith(SECRET_FIELDS)}
    found = _page(handler, path, query, values)
    return found if found is None or len(found) >= 4 else (*found, False)


def usage_range(query):
    """The ?range= of a usage chart: 24h, 7d or 30d."""
    chosen = query.get('range', ['24h'])[0]
    return chosen if chosen in ('24h', '7d', '30d') else '24h'


def tab_of(parts, tabs):
    """The tab named by a detail path's third part ('overview' for none), or None for an unknown tab."""
    key = parts[2] if len(parts) == 3 else 'overview'
    return key if key in dict(tabs) and (len(parts) == 2 or key != 'overview') else None


def crumbs(section, label, base, tabs, tab):
    """Breadcrumbs for a detail page: section, item, and the tab when it is not the first."""
    names = dict(tabs)
    if tab == 'overview':
        return [section, (label, None)]
    return [section, (label, base), (names[tab], None)]


def _page(handler, path, query, values):
    operator = handler.is_operator()
    token = handler.csrf()
    key = SIMPLE.get(path)
    parts = path.strip('/').split('/')
    if key == 'overview':
        infrastructure = view(handler, 'infrastructure')
        extra = pages_infra.attention_items(view(handler, 'provisions'), infrastructure, view(handler, 'providers')) if operator else []
        usage = view(handler, 'usage', range=usage_range(query))
        return 'Overview', '/', pages.overview(view(handler, 'fleet'), view(handler, 'customers'), view(handler, 'promotions'),
                                               view(handler, 'overview'), view(handler, 'backups'), extra, pages_infra.renewals_list(infrastructure),
                                               usage)
    if key == 'customers':
        return 'Customers', '/customers', (pages.customers(view(handler, 'customers'))
                                           + (pages_infra.economics_summary(view(handler, 'infrastructure')) if operator else ''))
    if key == 'new-demo':
        chosen = values.get('customer') or query.get('customer', [''])[0][:16]
        template = values.get('template') or query.get('template', [''])[0][:40]
        return 'Create a demo', '/customers', pages.new_demo(view(handler, 'customers'), token, chosen, template, values)
    if key == 'servers':
        return 'Servers', '/servers', (pages_infra.servers_intro(operator, view(handler, 'provisions'))
                                       + pages.server_rows(view(handler, 'fleet').get('servers', [])))
    if key == 'add-server':
        return 'Add a server', '/servers', pages_infra.add_server(view(handler, 'providers'), operator)
    if key == 'existing-server':
        return 'Connect an existing server', '/servers', pages_infra.existing_server(token, operator, values)
    if key == 'buy-server':
        return 'Buy a new server', '/servers', pages_infra.buy_server(view(handler, 'providers'), view(handler, 'provisions'),
                                                                     view(handler, 'customers'), query, token, values)
    if len(parts) == 3 and parts[:2] == ['servers', 'purchases']:
        data = view(handler, 'provisions')
        row = next((item for item in data['provisions'] if item['id'] == parts[2]), None)
        if row is None:
            return None
        busy = row['status'] in ('approved', 'creating')
        return row['label'], '/servers', pages_infra.purchase(row, data, token, operator, view(handler, 'providers')), busy and not values
    if key == 'applications':
        other = pages.applications(view(handler, 'resources'))
        other = other[other.index('</section>') + len('</section>'):] if '</section>' in other else ''
        return 'Applications', '/applications', pages_apps.app_list(view(handler, 'apps'), operator, other)
    if key == 'new-app':
        if operator and (query.get('source') == ['github'] or 'repo' in values):
            # Linked from an approved repository's page: owner, repository and branch arrive in the query.
            values = values or {key: query[key][0][:100] for key in ('owner', 'repo', 'branch') if key in query}
            github = view(handler, 'github')
            if github.get('connection') and not values:
                return 'Deploy from GitHub', '/applications', pages_apps.repository_picker(github, token)
            return 'Deploy from GitHub', '/applications', pages_apps.repository_form(token, values)
        servers = [row for row in view(handler, 'fleet').get('servers', []) if row['presence'] == 'online']
        return 'Deploy an application', '/applications', pages_apps.wizard(view(handler, 'apps'), view(handler, 'customers'), servers,
                                                                          view(handler, 'provisions'), query, token, values, operator)
    if path == '/applications/github':
        return 'GitHub repositories', '/applications', pages_apps.github_list(view(handler, 'github'), token, operator)
    if len(parts) == 4 and parts[:2] == ['applications', 'github'] and parts[3] == 'workflow':
        data = view(handler, 'github_workflow', repository=parts[2], framework=query.get('framework', [''])[0][:20])
        name = data['repository']['name']
        return (f'Release workflow: {name}', '/applications', pages_apps.github_workflow(data), False,
                [('Applications', '/applications'), ('GitHub repositories', '/applications/github'),
                 (name, f'/applications/github/{int(data["repository"]["id"])}'), ('Release workflow', None)])
    if len(parts) == 3 and parts[:2] == ['applications', 'github']:
        # The picker's GET form names the repository in the query; links name it in the path.
        ident = query.get('repository', [''])[0][:20] if parts[2] == 'open' else parts[2]
        data = view(handler, 'github_repository', repository=ident)
        if operator and data['repository']['present'] and data['connected'] and not data['administered']:
            data['kit'] = view(handler, 'github_workflow', repository=ident,
                               framework=(data.get('scan') or {}).get('framework') or '')
        return (data['repository']['name'], '/applications', pages_apps.github_repository(data, token, operator), False,
                [('Applications', '/applications'), ('GitHub repositories', '/applications/github'), (data['repository']['name'], None)])
    if len(parts) == 3 and parts[:2] == ['applications', 'approve'] and operator:
        data = view(handler, 'github_draft', draft=parts[2])
        return 'Approve a repository', '/applications', pages_apps.github_draft(data, token, values)
    if len(parts) == 3 and parts[:2] == ['applications', 'new'] and operator:
        data = view(handler, 'repository_review', review=parts[2])
        return 'Review GitHub release', '/applications', pages_apps.repository_confirm(data, token, values)
    if path == '/applications/releases':
        return 'Production releases', '/applications', pages_releases.releases_page(view(handler, 'releases'))
    if len(parts) == 3 and parts[:2] == ['applications', 'releases']:
        data = view(handler, 'release', release=parts[2])
        busy = data['release']['state'] == 'running'
        return (f'Release {data["release"]["project"]}', '/applications', pages_releases.release_page(data, token, operator),
                busy and not values)
    if len(parts) == 3 and parts[0] == 'applications' and parts[2] == 'promote' and operator:
        fields = {key: query[key][0][:200] for key in ('server', 'slug', 'domain', 'size', 'target') if key in query}
        fields.update({key: values[key] for key in ('server', 'slug', 'domain', 'size', 'target') if key in values})
        data = view(handler, 'release_plan', instance=parts[1], preview=True, **fields)
        return 'Promote to production', '/applications', pages_releases.promote_page(data, token, {**fields, **values})
    if len(parts) in (2, 3) and parts[0] == 'applications' and parts[1] not in ('new', 'github', 'approve', 'releases'):
        tab = tab_of(parts, pages.APP_TABS)
        if tab is None:
            return None
        data = view(handler, 'app', instance=parts[1])
        if tab in ('overview', 'metrics'):
            data['usage'] = view(handler, 'app-usage', instance=parts[1], range=usage_range(query))
        busy = any(item['status'] == 'running' for item in data['deployments']) or data['app']['status'] in ('provisioning', 'waiting for server')
        name = data['app'].get('company') or data['app']['project']
        trail = crumbs(('Applications', '/applications'), name, f'/applications/{parts[1]}', pages.APP_TABS, tab)
        return (f'{data["app"]["company"]}: {data["title"]}', '/applications', pages_apps.app_page(data, token, operator, tab),
                busy and not values and tab == 'overview', trail)
    if key == 'resources':
        return 'Resources', '/resources', pages.resources(view(handler, 'resources'), token, operator)
    if key == 'deployments':
        return 'Deployments', '/deployments', pages_apps.deployments(view(handler, 'apps'), view(handler, 'overview'))
    if key == 'backups':
        data = view(handler, 'backups')
        running = any(job['status'] in ('queued', 'dispatched', 'running') for job in data.get('jobs', []))
        return 'Backups', '/backups', pages.backups(data, token, operator), running and not values
    if len(parts) == 3 and parts[0] == 'backups':
        data = view(handler, 'backup', server=parts[1], project=parts[2])
        running = any(job['status'] in ('queued', 'dispatched', 'running') for job in data.get('jobs', []))
        name = (data.get('instance') or {}).get('company') or parts[2]
        return f'Backups: {name}', '/backups', pages.backup_detail(data, token, operator), running and not values
    if key == 'alerts':
        items = pages.attention(view(handler, 'fleet'), view(handler, 'customers'), view(handler, 'promotions'), view(handler, 'overview'),
                                view(handler, 'backups'))
        return 'Alerts', '/alerts', pages.alerts(items)
    if key == 'activity':
        return 'Activity', '/activity', pages_infra.activity(view(handler, 'audit'), view(handler, 'customers'))
    if key == 'settings':
        provisions = view(handler, 'provisions')
        return 'Settings', '/settings', (pages.settings(view(handler, 'customers'), view(handler, 'onboarding'), token, operator)
                                         + pages_infra.provider_settings(view(handler, 'providers'), provisions, token, operator)
                                         + pages_infra.spending_settings(provisions, token, operator)
                                         + pages_apps.sources_settings(view(handler, 'apps'), token, operator)
                                         + pages_apps.zones_settings(view(handler, 'apps'), token, operator)
                                         + pages_apps.github_settings(view(handler, 'github'), token, operator)
                                         + pages.backup_settings(view(handler, 'backups'), token, operator))
    if key == 'search':
        text = query.get('q', [''])[0][:80]
        apps = view(handler, 'apps').get('apps', []) if text.strip() else []
        servers = view(handler, 'fleet').get('servers', []) if text.strip() else []
        people = view(handler, 'customers').get('customers', []) if text.strip() else []
        return 'Search', '/search', pages.search(text, servers, apps, people), False, None, text
    if key == 'more':
        return 'More', '/more', pages.more()
    if len(parts) in (2, 3) and parts[0] == 'customers' and parts[1] != 'new-demo':
        tab = tab_of(parts, pages.CUSTOMER_TABS)
        if tab is None:
            return None
        data = view(handler, 'customer', customer=parts[1])
        provisioning = any(item['status'] == 'provisioning' for item in data['customer']['instances'])
        hosting = (pages_infra.customer_hosting(view(handler, 'infrastructure'), parts[1], token, operator, f'/customers/{parts[1]}/settings')
                   if tab == 'settings' else '')
        trail = crumbs(('Customers', '/customers'), data['customer']['company'], f'/customers/{parts[1]}', pages.CUSTOMER_TABS, tab)
        return (data['customer']['company'], '/customers', pages.customer(data, token, operator, values, tab, hosting),
                provisioning and not values and tab == 'overview', trail)
    if len(parts) == 2 and parts[0] == 'promotions':
        plan = view(handler, 'promotion', plan=parts[1])
        return 'Promote to production', '/customers', pages.promotion(plan, token, operator), pages.promotion_running(plan) and not values
    if len(parts) in (2, 3) and parts[0] == 'servers' and parts[1] not in ('new', 'purchases'):
        tab = tab_of(parts, pages.SERVER_TABS)
        if tab is None:
            return None
        chosen = query.get('range', ['24h'])[0]
        detail = view(handler, 'server', server=parts[1], range=chosen if chosen in ('1h', '24h', '7d', '30d') else '24h')
        onboarding = view(handler, 'onboarding')
        record = next((item for item in onboarding.get('onboarding', []) if item['server'] == parts[1]), None)
        # Bootstrapped but not reporting yet: the only open step is waiting, so refreshing loses nothing.
        waiting = bool(record and record['status'] == 'bootstrapped' and detail['server']['presence'] == 'awaiting first report')
        manage = ''
        if tab == 'settings':
            infrastructure = view(handler, 'infrastructure')
            item = next((entry for entry in infrastructure['servers'] if entry['host'] == parts[1]), None)
            manage = pages_infra.server_management(item, view(handler, 'customers'), view(handler, 'providers') if operator else {},
                                                   token, operator, f'/servers/{parts[1]}/settings')
            if operator:
                apps = [row for row in view(handler, 'apps').get('apps', []) if row['server'] == parts[1]]
                manage += pages_infra.server_removal(detail['server'], apps, token, f'/servers/{parts[1]}/settings')
        trail = crumbs(('Servers', '/servers'), detail['server']['label'], f'/servers/{parts[1]}', pages.SERVER_TABS, tab)
        return (detail['server']['label'], '/servers', pages.server(detail, onboarding, token, operator, tab, manage),
                waiting and tab == 'overview', trail)
    return None


def github_return(handler, path, query):
    """GitHub sends the operator's browser back here after creating the App, then after installing it.

    These are GET requests by GitHub's design, so they act only with a one-time state Deploy issued to this operator."""
    if not handler.is_operator():
        return handler.respond(403, 'Operator role required', 'text/plain')

    def one(key):
        return (query.get(key) or [''])[0]
    try:
        if path == '/github/created':
            result = handler.control('github-manifest-created', code=one('code'), state=one('state'))
            return handler.respond(303, '', 'text/plain', {'Location': result['url']})
        if not one('state'):
            return get(handler, '/settings', {}, 'GitHub installed the App. Select Finish connecting to list your repositories.')
        handler.control('github-manifest-installed', installation=one('installation_id'), state=one('state'))
    except ControlError as error:
        return get(handler, '/settings', {}, '!' + str(error), 409)
    return handler.respond(303, '', 'text/plain', {'Location': '/settings?ok=github#github'})


def get(handler, path, query, notice='', status=200, values=None):
    if not PATH.fullmatch(path):
        return handler.respond(404, 'Not found', 'text/plain')
    if path in ('/github/created', '/github/installed'):
        return github_return(handler, path, query)
    ok = query.get('ok', [''])[0]
    notice = notice or pages.OK_MESSAGES.get(ok, '')
    try:
        found = page(handler, path, query, values)
    except ControlError as error:
        if 'not found' in str(error).lower():
            return handler.respond(404, 'Not found', 'text/plain')
        found = ('Unavailable', '/', pages.empty('This page is unavailable', str(error)), False)
        status = 503
    if found is None:
        return handler.respond(404, 'Not found', 'text/plain')
    title, active, body, refresh, *extra = found
    trail, text = (list(extra) + [None, ''])[:2]
    mode = 'Operator' if handler.is_operator() else 'Viewer'
    handler.respond(status, pages.layout(title, active, body, notice, handler.actor or '', mode, refresh, trail, text))


def within(back, base):
    """The tab of base the form came from (back), or base itself."""
    return back if back and back.startswith(base + '/') else base


def destination(route, fields, result):
    """Where a successful form returns to, with a fixed message key."""
    if route == 'demo-create':
        return f'/customers/{result["customer"]}?ok=demo'
    if route == 'customer-create':
        return f'/customers/{result}?ok=customer'
    if route == 'promotion-start':
        return f'/promotions/{result}?ok=promotion'
    if route.startswith('promotion-'):
        # Land on the stage that was acted on, with a message naming what happened.
        phrase = str(fields.get('confirmation', '')).strip()
        key, stage = {
            # A clean start confirms in one step; a selective one first counts (scope only), then confirms.
            'promotion-select': ('selected' if fields.get('confirm') or not any(name.startswith('scope.') for name in fields)
                                 else 'counted', 'selection'),
            'promotion-domain': ('domain', 'domain'),
            'promotion-approve': ('live', 'go-live') if phrase.startswith('GO LIVE') else ('retired', 'retire-demo'),
            'promotion-retry': ('retried', None),
            'promotion-rollback': ('rolled back', None),
        }.get(route, ('saved', None))
        anchor = f'#stage-{stage}' if stage else '#stages'
        return f'/promotions/{fields["plan"]}?ok={urllib.parse.quote(key)}{anchor}'
    if route == 'register':
        return f'/servers/{fields["host"]}?ok=registered'
    if route == 'provision-quote':
        return f'/servers/purchases/{result["provision"]}?ok=quoted'
    if route in ('provision-approve', 'provision-check', 'provision-cancel'):
        key = {'provision-approve': 'purchase-queued', 'provision-check': 'checked', 'provision-cancel': 'cancelled'}[route]
        return f'/servers/purchases/{fields["provision"]}?ok={key}'
    if route.startswith('provider-'):
        return f'/settings?ok={"connected" if route == "provider-connect" else "saved"}'
    if route == 'spending-settings':
        return '/settings?ok=saved'
    if route.startswith('server-'):
        return within(fields.get('back'), '/servers/' + fields['host']) + '?ok=saved'
    if route in ('release-promote', 'release-rollback', 'release-resolve'):
        word = {'release-promote': 'promoting', 'release-rollback': 'rolling-back', 'release-resolve': 'resolved'}[route]
        return f'/applications/releases/{result["release"]}?ok={word}'
    if route == 'repository-review':
        return f'/applications/new/{result["review"]}'
    if route in ('app-deploy', 'repository-deploy'):
        return f'/applications/{result["instance"]}?ok=deploying'
    if route == 'repository-update':
        return f'/applications/{result["instance"]}?ok=updating'
    if route == 'app-clone':
        return f'/applications/{result["instance"]}?ok=deploying'
    if route == 'app-delete':
        return f'/applications/{fields["instance"]}?ok=deleting'
    if route.startswith('app-'):
        return f'/applications/{fields["instance"]}?ok=' + {'app-secrets': 'secrets', 'app-update': 'updating', 'app-rollback': 'updating',
                                                            'app-archive': 'archiving', 'app-unarchive': 'queued', 'app-health': 'queued', 'app-db-rotate': 'queued',
                                                            'app-go-live': 'live'}[route]
    if route in ('source-connect', 'source-refresh', 'zone-connect'):
        return '/settings?ok=saved'
    if route == 'github-manifest-finish':
        return '/settings?ok=github#github'
    if route == 'github-manifest-cancel':
        return '/settings?ok=saved#github'
    if route in ('github-connect', 'github-disconnect'):
        return f'/settings?ok={"github" if route == "github-connect" else "saved"}#github'
    if route == 'github-refresh':
        return '/applications/github?ok=refreshed'
    if route == 'github-inspect':
        return f'/applications/approve/{result["draft"]}'
    if route in ('github-approve', 'github-revoke', 'github-scan', 'github-suggest'):
        word = {'github-approve': 'approved', 'github-revoke': 'revoked', 'github-scan': 'checked', 'github-suggest': 'suggested'}[route]
        return f'/applications/github/{result["repository_id"]}?ok={word}'
    if route in ('github-ai-key', 'github-ai-remove'):
        return '/settings?ok=saved#github-ai'
    if route == 'customer-account':
        return within(fields.get('back'), '/customers/' + fields['customer']) + '?ok=saved'
    if route.startswith('onboard-') and fields.get('server'):
        return f'/servers/{fields["server"]}?ok=saved'
    if route == 'template-register':
        return '/settings?ok=template'
    if route.startswith('backup-') or route.startswith('controller-backup'):
        target = f'/backups/{fields["server"]}/{fields["project"]}' if fields.get('server') and fields.get('project') else (fields.get('back') or '/backups')
        key = {'backup-now': 'backup-queued', 'backup-test': 'test-queued', 'backup-restore': 'restore-queued',
               'backup-protect': 'protecting', 'backup-recover': 'recovery-queued', 'controller-backup-now': 'backup-queued'}.get(route, 'saved')
        return f'{target if route != "backup-settings" else "/settings"}?ok={key}' + ('#backups' if route == 'backup-settings' else '')
    if route == 'demo-extend':
        return f'{fields.get("back") or "/customers"}?ok=extended'
    back = fields.get('back') or '/'
    specific = {'demo-suspend': 'paused', 'demo-resume': 'resumed', 'login-rotate': 'password'}
    return f'{back}?ok={specific.get(route) or ("queued" if route in ("confirm", "remote-logs") else "saved")}'


def post(handler, route, fields):
    back = fields.pop('back', '/') or '/'
    if not PATH.fullmatch(back):
        back = '/'
    if route not in FORMS or not allowed(route, fields):
        return handler.respond(400, 'Invalid operation fields', 'text/plain')
    if route == 'github-manifest-start':
        fields = {**fields, 'origin': handler.public_origin}
    try:
        result = handler.control(route, **fields)
    except ControlError as error:
        return get(handler, back, {}, '!' + str(error), 409, fields)
    if route == 'github-manifest-start':
        return handler.respond(200, pages.layout('Connect GitHub', '/settings', pages_apps.github_handoff(result), '',
                                                 handler.actor or '', 'Operator'), forms='https://github.com')
    if route == 'review':
        mode = 'Operator'
        return handler.respond(200, pages.layout('Confirm', back, pages.confirm(result, handler.csrf()), '', handler.actor or '', mode))
    if route == 'reveal':
        return handler.respond(200, pages.layout('Login', back, pages.credentials(result, back), '', handler.actor or '', 'Operator'))
    if route == 'controller-backup-reveal':
        return handler.respond(200, pages.layout('Recovery credentials', back, pages.credentials(result, back), '', handler.actor or '', 'Operator'))
    handler.respond(303, '', 'text/plain', {'Location': destination(route, {**fields, 'back': back}, result)})
