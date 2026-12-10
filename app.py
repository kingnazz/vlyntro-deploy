import os, json, sqlite3, hmac, hashlib, base64, re, datetime, threading, urllib.request, urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from access import ASSERTION_HEADER, Access
from control import ControlError, call
from management import render_management
from dashboard import esc, metric, render_host
from inventory import Monitor

KINDS = {'applications':'applicationId','compose':'composeId','postgres':'postgresId','mysql':'mysqlId','mariadb':'mariadbId','mongo':'mongoId','redis':'redisId','libsql':'libsqlId'}
STATES = ('Demo','Awaiting purchase','Purchased','Production','Suspended','Archived')

def flatten(projects):
    if not isinstance(projects,list): raise ValueError('Unexpected project response')
    out=[]
    for p in projects:
        for e in p.get('environments',[]):
            for kind, field in KINDS.items():
                for s in e.get(kind,[]) or []:
                    if not s.get(field): continue
                    out.append({'id':kind+':'+str(s[field]),'name':s.get('name') or s[field], 'project':p.get('name',''), 'environment':e.get('name',''), 'kind':kind,'server':s.get('serverId'),'runtime':s.get('applicationStatus','Unknown')})
    return out

def safe_servers(raw):
    if not isinstance(raw,list): raise ValueError('Unexpected server response')
    return [{'id':str(s.get('serverId','')),'name':str(s.get('name','Unnamed')),'type':str(s.get('serverType',''))} for s in raw]

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

def fetch(endpoint):
    if endpoint not in ('project.all','server.all'): raise ValueError('Read-only endpoint required')
    base=os.environ['DOKPLOY_URL'].rstrip('/')
    u=urllib.parse.urlsplit(base)
    if u.scheme!='https' or not u.hostname or u.username or u.password or u.query or u.fragment or u.path: raise ValueError('DOKPLOY_URL must be an HTTPS origin')
    req=urllib.request.Request(base+'/api/'+endpoint,headers={'x-api-key':os.environ['DOKPLOY_API_KEY'],'Accept':'application/json'})
    with urllib.request.build_opener(NoRedirect()).open(req,timeout=8) as r:
        data=r.read(8*1024*1024+1)
        if len(data)>8*1024*1024: raise ValueError('Response too large')
        return json.loads(data)

def sample():
    return [{'id':'applications:sample','name':'Example CRM','project':'Example customer','environment':'development','kind':'applications','server':'sample-dev','runtime':'done'}],[{'id':'sample-dev','name':'Example dev server','type':'deploy'}]

def db():
    conn=sqlite3.connect(os.getenv('DB_PATH','data/deploy.db'),timeout=5)
    conn.execute('CREATE TABLE IF NOT EXISTS lifecycle (id TEXT PRIMARY KEY, state TEXT NOT NULL, expires TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS audit (at TEXT NOT NULL, id TEXT NOT NULL, state TEXT NOT NULL, expires TEXT NOT NULL)')
    return conn

def update(id,state,expires):
    if state not in STATES or not re.fullmatch(r'[a-z]+:[A-Za-z0-9_-]{1,128}',id): raise ValueError('Invalid record')
    if expires: datetime.date.fromisoformat(expires)
    with closing(db()) as c, c:
        c.execute('INSERT INTO lifecycle VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state, expires=excluded.expires',(id,state,expires))
        c.execute('INSERT INTO audit VALUES (?,?,?,?)',(datetime.datetime.now(datetime.timezone.utc).isoformat(),id,state,expires))

def load():
    demo=os.getenv('DEMO_MODE')=='1'
    if demo: items,servers=sample()
    elif provider_configured(): items,servers=flatten(fetch('project.all')),safe_servers(fetch('server.all'))
    else: items,servers=[],[]
    return items,servers,demo

def provider_configured():
    return all(os.getenv(key) for key in ('DOKPLOY_URL', 'DOKPLOY_API_KEY'))


def render(items, servers, demo, csrf, error='', host='', management='', mode='Read-only deployment monitoring'):
    provider = demo or provider_configured()
    if provider:
        with closing(db()) as conn:
            meta = {row[0]: row[1:] for row in conn.execute('SELECT * FROM lifecycle')}
            audit = conn.execute('SELECT at,id,state,expires FROM audit ORDER BY rowid DESC LIMIT 10').fetchall()
    else:
        meta, audit = {}, []
    names={s['id']:s['name'] for s in servers}
    rows=[]
    for i in items:
        state,expires=meta.get(i['id'],('',''))
        opts='<option value="" disabled'+(' selected' if not state else '')+'>Unclassified</option>'+''.join(f'<option'+(' selected' if x==state else '')+'>'+esc(x)+'</option>' for x in STATES)
        due=''
        if expires and state in ('Demo','Awaiting purchase'):
            days=(datetime.date.fromisoformat(expires)-datetime.date.today()).days
            if days<=7: due=f'<small class="warning">'+('Expired' if days<0 else f'Due in {days} days')+'</small>'
        rows.append(f'''<tr><td><strong>{esc(i['name'])}</strong><small>{esc(i['project'])} / {esc(i['environment'])}</small></td><td>{esc(i['kind'])}</td><td>{esc(names.get(i['server'],'Not reported'))}</td><td><span class="pill">{esc(i['runtime'])}</span></td><td><form method="post" action="/lifecycle"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{esc(i['id'])}"><select name="state" aria-label="Lifecycle state" required>{opts}</select><input name="expires" type="date" value="{esc(expires)}" aria-label="Demo expiration"><button>Save</button></form>{due}</td></tr>''')
    cards = ''.join(metric(label, value) for label, value in [
        ('Projects', len({i['project'] for i in items})), ('Services', len(items)),
        ('Servers', len(servers)),
        ('Demo services', sum(meta.get(i['id'], ('',))[0] in ('Demo', 'Awaiting purchase') for i in items)),
    ])
    serverrows = ''.join(
        f'<div class="server"><strong>{esc(server["name"])}</strong><small>{esc(server["type"])}</small></div>'
        for server in servers
    ) or '<p>No servers returned.</p>'
    activity = ''.join(f'<li>{esc(at[:19])} UTC · {esc(id)} → {esc(state)} {esc(exp)}</li>'
                       for at, id, state, exp in audit) or '<li>No changes yet.</li>'
    provider_sections = f'''<section class="metrics" aria-label="Provider inventory">{cards}</section>
      <section id="services"><h2>Project services</h2><p>Classify deployments and track demo expiry.</p>
      <div class="scroll" tabindex="0" role="region" aria-label="Project services"><table><thead><tr>
      <th scope="col">Service / project</th><th scope="col">Type</th><th scope="col">Server</th>
      <th scope="col">Provider status</th><th scope="col">Lifecycle / expiry</th></tr></thead>
      <tbody>{''.join(rows) or '<tr><td colspan="5">No inventory available.</td></tr>'}</tbody></table></div></section>
      <section id="servers"><h2>Provider servers</h2>{serverrows}</section>
      <section id="audit"><h2>Recent lifecycle activity</h2><ul>{activity}</ul></section>''' if provider else ''
    host_nav = ('<a href="#health">Health</a><a href="#containers">Containers</a>'
                '<a href="#history">History</a><a href="#inventory">Inventory</a>') if 'id="health"' in host else ''
    project_nav = '<a href="#projects">Projects</a><a href="#fleet">Servers</a>' if 'id="projects"' in host or management else ''
    operations_nav = '<a href="#operations">Operations</a>' if 'id="operations"' in host or 'id="operations"' in management else ''
    provider_nav = '<a href="#services">Services</a><a href="#servers">Servers</a><a href="#audit">Lifecycle</a>' if provider else ''
    notice = '<div class="notice">EXAMPLE DATA ONLY</div>' if demo else ''
    alert = f'<div class="notice warning" role="status">{esc(error)}</div>' if error else ''
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
      <title>Vlyntro Deploy</title><link rel="icon" type="image/svg+xml" href="/brand.svg">
      <link rel="stylesheet" href="/style.css"></head>
      <body><a href="#overview" class="skip">Skip to content</a><aside><div class="brand"><img src="/brand.svg" width="34" height="34" alt="">
      <div class="brand-name">vlyntro<span aria-hidden="true">.</span><strong>Deploy</strong></div></div><nav aria-label="Dashboard">
      <a href="#overview" class="overview-link">Overview</a>{project_nav}{operations_nav}{host_nav}{provider_nav}</nav></aside>
      <main id="overview"><header><div><h1>Infrastructure overview</h1><p>{esc(mode)}</p></div>
      <a class="refresh" href="/" aria-label="Refresh dashboard">Refresh</a></header>{notice}{alert}{management}{host}{provider_sections}</main></body></html>'''

class Handler(BaseHTTPRequestHandler):
    timeout = 10
    monitor = None
    access = None
    control_socket = None
    public_origin = 'https://deploy.vlyntro.com'
    actor = None
    assertion = ''
    fleet_mode = False

    def is_operator(self):
        return bool(self.access and self.control_socket and self.actor in self.access.operators)


    def authorized(self):
        expected='Basic '+base64.b64encode(('admin:'+os.environ['ADMIN_PASSWORD']).encode()).decode()
        return hmac.compare_digest(self.headers.get('Authorization','').encode(),expected.encode())
    def csrf(self):
        binding = hashlib.sha256(self.assertion.encode()).hexdigest() if self.access else 'local'
        return hmac.new(os.environ['CSRF_SECRET'].encode(),
                        ('vlyntro-form-v2:' + binding).encode(), hashlib.sha256).hexdigest()
    def respond(self,status,body='',kind='text/html; charset=utf-8',extra=None,forms=''):
        # forms: one extra form target for this response only (the GitHub App hand-off page posts to github.com).
        targets = "'self'" + (' ' + forms if forms in ('https://github.com',) else '')
        self.send_response(status)
        self.send_header('Content-Type',kind); self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','same-origin' if self.access else 'no-referrer');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Security-Policy',"default-src 'none'; img-src 'self'; style-src 'self'; font-src 'self'; form-action " + targets + "; frame-ancestors 'none'; base-uri 'none'")
        for k,v in (extra or {}).items(): self.send_header(k,v)
        raw=body if isinstance(body, bytes) else body.encode();self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def guard(self):
        if self.access:
            values = self.headers.get_all(ASSERTION_HEADER, [])
            self.assertion = values[0] if len(values) == 1 else ''
            self.actor = self.access.identity(self.assertion)
            if not self.actor:
                self.respond(401, 'Cloudflare Access identity required', 'text/plain')
            return bool(self.actor)
        if not self.authorized(): self.respond(401,'Authentication required','text/plain',{'WWW-Authenticate':'Basic realm="Vlyntro Deploy", charset="UTF-8"'});return False
        return True
    def control(self, route, **fields):
        if not self.control_socket or not self.actor:
            raise ControlError('Execution service is unavailable')
        return call(self.control_socket, self.assertion, route, **fields)

    def index(self, draft=None, logs=None, notice='', status=None):
        try:
            items, servers, demo = load()
            error = ''
        except Exception:
            items, servers, demo = [], [], False
            error = 'Inventory unavailable. Check Dokploy connectivity and API configuration.'
        snapshot = None
        if self.monitor:
            snapshot, releases, freshness = self.monitor.view()
        overview = None
        if self.control_socket:
            try:
                overview = self.control('overview')
            except ControlError:
                notice = 'Execution service is unavailable. Inventory remains available.'
        operator = bool(overview is not None and self.access and self.actor in self.access.operators)
        token = self.csrf()
        controls = render_management(snapshot, overview, token, operator, draft, logs, notice)
        host = ''
        if self.monitor:
            host = render_host(snapshot, releases, freshness, controls)
            if snapshot is not None:
                controls = ''
        code = status or (503 if error or (self.monitor and snapshot is None) else 200)
        mode = 'Operator access · Server monitoring' if operator else 'Read-only deployment monitoring'
        self.respond(code, render(items, servers, demo, token, error, host, controls, mode))

    def do_GET(self):
        if not self.guard():
            return
        path = urllib.parse.urlsplit(self.path)
        if path.path == '/style.css' and not path.query:
            return self.respond(200, Path(__file__).with_name('style.css').read_text(), 'text/css; charset=utf-8')
        if path.path == '/brand.svg' and not path.query:
            return self.respond(200, Path(__file__).with_name('brand.svg').read_text(), 'image/svg+xml')
        if path.path == '/manrope.woff2' and not path.query:
            return self.respond(200, Path(__file__).with_name('manrope.woff2').read_bytes(), 'font/woff2',
                                {'Cache-Control': 'private, max-age=86400'})
        if self.fleet_mode:
            import console
            query = urllib.parse.parse_qs(path.query, max_num_fields=4) if path.query.count('&') < 4 else {}
            return console.get(self, path.path, query)
        if path.path != '/':
            return self.respond(404, 'Not found', 'text/plain')
        if path.query:
            query = urllib.parse.parse_qs(path.query, max_num_fields=4) if path.query.count('&') < 4 else {}
            project = query.get('logs', [])
            if len(project) == 1 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', project[0]):
                try:
                    return self.index(logs=self.control('logs', project=project[0]))
                except ControlError as error:
                    return self.index(notice=str(error), status=403)
            return self.respond(404, 'Not found', 'text/plain')
        self.index()

    def form(self, limit=4096, fields=8):
        length = int(self.headers.get('Content-Length', '0'))
        if (not 0 < length <= limit or self.headers.get('Transfer-Encoding') or
                len(self.headers.get_all('Content-Length', [])) != 1 or
                self.headers.get_content_type() != 'application/x-www-form-urlencoded'):
            raise ValueError('Invalid form')
        data = urllib.parse.parse_qs(self.rfile.read(length).decode(), keep_blank_values=True, max_num_fields=fields)
        if any(len(values) != 1 for values in data.values()):
            raise ValueError('Repeated form values')
        return {key: values[0] for key, values in data.items()}

    def do_POST(self):
        if not self.guard():
            return
        route = self.path.removeprefix('/control/')
        if self.fleet_mode:
            return self.fleet_post(route)
        routes = {'review', 'confirm', 'register', 'migration'}
        control_route = self.path.startswith('/control/') and route in routes and self.control_socket and self.access
        lifecycle = self.path == '/lifecycle' and not self.access and (provider_configured() or os.getenv('DEMO_MODE') == '1')
        if not (control_route or lifecycle):
            return self.respond(404, 'Not found', 'text/plain')
        if self.access and self.headers.get_all('Origin', []) != [self.public_origin]:
            return self.respond(403, 'Invalid request origin', 'text/plain')
        try:
            fields = self.form()
        except (ValueError, OSError):
            return self.respond(400, 'Invalid form', 'text/plain')
        if not hmac.compare_digest(fields.pop('csrf', '').encode(), self.csrf().encode()):
            return self.respond(403, 'Invalid request token', 'text/plain')
        if control_route:
            if self.actor not in self.access.operators:
                return self.respond(403, 'Operator role required', 'text/plain')
            accepted = {
                'review': ('project', 'action'), 'confirm': ('id', 'confirmation'),
                'register': ('host', 'label', 'environment'), 'migration': ('project', 'destination'),
            }
            if set(fields) != set(accepted[route]):
                return self.respond(400, 'Invalid operation fields', 'text/plain')
            try:
                result = self.control(route, **fields)
            except ControlError as error:
                return self.index(notice=str(error), status=409)
            if route == 'review':
                return self.index(draft=result)
            destination = '/#operations' if route == 'confirm' else '/#fleet'
            return self.respond(303, '', 'text/plain', {'Location': destination})
        try:
            items, _, _ = load()
            if fields['id'] not in {i['id'] for i in items}:
                raise ValueError()
            update(fields['id'], fields['state'], fields['expires'])
        except Exception:
            return self.respond(400, 'Could not save lifecycle record. Check inputs and inventory connection.', 'text/plain')
        self.respond(303, '', 'text/plain', {'Location': '/'})
    def fleet_post(self, route):
        import console
        if not (self.path.startswith('/control/') and route in console.FORMS and self.control_socket and self.access):
            return self.respond(404, 'Not found', 'text/plain')
        if self.headers.get_all('Origin', []) != [self.public_origin]:
            return self.respond(403, 'Invalid request origin', 'text/plain')
        try:
            fields = self.form(console.FORMS[route][2], 64)
        except (ValueError, OSError):
            return self.respond(400, 'Invalid form', 'text/plain')
        if not hmac.compare_digest(fields.pop('csrf', '').encode(), self.csrf().encode()):
            return self.respond(403, 'Invalid request token', 'text/plain')
        if not self.is_operator():
            return self.respond(403, 'Operator role required', 'text/plain')
        return console.post(self, route, fields)

    def log_message(self,fmt,*args): pass

def main():
    auth_mode = os.getenv('AUTH_MODE', 'basic')
    if auth_mode not in ('basic', 'cloudflare'):
        raise SystemExit('Invalid authentication mode')
    if auth_mode == 'cloudflare':
        Handler.access = Access.configured()
        Handler.public_origin = os.getenv('PUBLIC_ORIGIN', 'https://deploy.vlyntro.com')
    Handler.control_socket = os.getenv('CONTROL_SOCKET')
    Handler.fleet_mode = os.getenv('DASHBOARD_MODE') == 'fleet'
    if Handler.fleet_mode and not (Handler.control_socket and auth_mode == 'cloudflare'):
        raise SystemExit('Fleet mode requires Cloudflare Access and the controller socket')
    if Handler.control_socket and auth_mode != 'cloudflare':
        raise SystemExit('Execution service requires Cloudflare Access')
    for key in ('CSRF_SECRET',) if Handler.access else ('ADMIN_PASSWORD', 'CSRF_SECRET'):
        if len(os.getenv(key,''))<32: raise SystemExit(key+' must be at least 32 characters')
    demo = os.getenv('DEMO_MODE') == '1'
    snapshot_path = os.getenv('INVENTORY_FILE')
    if demo and snapshot_path:
        raise SystemExit('Use a separate process and database for demo mode')
    if not (demo or snapshot_path or provider_configured() or Handler.fleet_mode):
        raise SystemExit('Configure INVENTORY_FILE, Dokploy, or DEMO_MODE=1')
    db_path = os.getenv('DB_PATH', 'data/deploy.db')
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(db()):
        pass
    stop = threading.Event()
    if snapshot_path:
        monitor = Monitor(snapshot_path, db_path)
        monitor.refresh()
        Handler.monitor = monitor
        threading.Thread(target=monitor.run, args=(stop,), daemon=True).start()
    try:
        with ThreadingHTTPServer((os.getenv('BIND_HOST','127.0.0.1'), int(os.getenv('PORT','8080'))), Handler) as server:
            server.serve_forever()
    finally:
        stop.set()
if __name__=='__main__': main()
