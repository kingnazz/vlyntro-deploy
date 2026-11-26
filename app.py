import os, json, sqlite3, hmac, hashlib, base64, secrets, re, html, datetime, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

KINDS = {'applications':'applicationId','compose':'composeId','postgres':'postgresId','mysql':'mysqlId','mariadb':'mariadbId','mongo':'mongoId','redis':'redisId','libsql':'libsqlId'}
STATES = ('Demo','Awaiting purchase','Purchased','Production','Suspended','Archived')

def esc(v): return html.escape(str(v or ''), quote=True)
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
    with db() as c:
        c.execute('INSERT INTO lifecycle VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state, expires=excluded.expires',(id,state,expires))
        c.execute('INSERT INTO audit VALUES (?,?,?,?)',(datetime.datetime.now(datetime.timezone.utc).isoformat(),id,state,expires))

def load():
    demo=os.getenv('DEMO_MODE')=='1'
    if demo: items,servers=sample()
    else: items,servers=flatten(fetch('project.all')),safe_servers(fetch('server.all'))
    return items,servers,demo

def render(items,servers,demo,csrf,error=''):
    with db() as c: meta={r[0]:r[1:] for r in c.execute('SELECT * FROM lifecycle')}; audit=c.execute('SELECT at,id,state,expires FROM audit ORDER BY rowid DESC LIMIT 10').fetchall()
    names={s['id']:s['name'] for s in servers}
    rows=[]
    for i in items:
        state,expires=meta.get(i['id'],('',''))
        opts='<option value="" disabled'+(' selected' if not state else '')+'>Unclassified</option>'+''.join(f'<option'+(' selected' if x==state else '')+'>'+esc(x)+'</option>' for x in STATES)
        due=''
        if expires and state in ('Demo','Awaiting purchase'):
            days=(datetime.date.fromisoformat(expires)-datetime.date.today()).days
            if days<=7: due=f'<small class="warning">'+('Expired' if days<0 else f'Due in {days} days')+'</small>'
        rows.append(f'''<tr><td><strong>{esc(i['name'])}</strong><small>{esc(i['project'])} / {esc(i['environment'])}</small></td><td>{esc(i['kind'])}</td><td>{esc(names.get(i['server'],'Not reported'))}</td><td><span class="pill">{esc(i['runtime'])}</span></td><td><form method="post" action="/lifecycle"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{esc(i['id'])}"><select name="state" required>{opts}</select><input name="expires" type="date" value="{esc(expires)}" aria-label="Demo expiration"><button>Save</button></form>{due}</td></tr>''')
    cards=''.join(f'<div class="metric"><small>{label}</small><b>{value}</b></div>' for label,value in [('Projects',len({i['project'] for i in items})),('Services',len(items)),('Servers',len(servers)),('Demo services',sum(meta.get(i['id'],('',))[0] in ('Demo','Awaiting purchase') for i in items))])
    serverrows=''.join(f'<div class="server"><strong>{esc(s["name"])}</strong><small>{esc(s["type"])}</small></div>' for s in servers) or '<p>No servers returned.</p>'
    history=''.join(f'<li>{esc(at[:19])} UTC · {esc(id)} → {esc(state)} {esc(exp)}</li>' for at,id,state,exp in audit) or '<li>No changes yet.</li>'
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Vlyntro Deploy</title><link rel="stylesheet" href="/style.css"><body><aside><div class="brand"><span>V</span> Vlyntro <small>DEPLOY</small></div><a href="/">Overview</a><a href="#services">Services</a><a href="#servers">Servers</a><a href="#audit">Activity</a><p>CONTROL PLANE / V0.1</p></aside><main><header><div><small>INFRASTRUCTURE / OVERVIEW</small><h1>Deployment control</h1><p>Manage your project inventory and customer lifecycle.</p></div><a class="refresh" href="/">Refresh inventory</a></header><div class="notice">{'EXAMPLE DATA ONLY' if demo else 'READ-ONLY INFRASTRUCTURE ACCESS'} · Lifecycle changes are labels only. No services are stopped, moved or deleted.</div>{'<div class="notice warning">'+esc(error)+'</div>' if error else ''}<section class="metrics">{cards}</section><section id="services"><h2>Project services</h2><p>Classify deployments and track demo expiry.</p><div class="scroll"><table><thead><tr><th>Service / project</th><th>Type</th><th>Server</th><th>Provider status</th><th>Lifecycle / expiry</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="5">No inventory available.</td></tr>'}</tbody></table></div></section><section id="servers"><h2>Servers</h2>{serverrows}</section><section id="audit"><h2>Recent lifecycle activity</h2><ul>{history}</ul></section></main></body></html>'''

class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        expected='Basic '+base64.b64encode(('admin:'+os.environ['ADMIN_PASSWORD']).encode()).decode()
        return hmac.compare_digest(self.headers.get('Authorization','').encode(),expected.encode())
    def csrf(self): return hmac.new(os.environ['CSRF_SECRET'].encode(),b'vlyntro-lifecycle-v1',hashlib.sha256).hexdigest()
    def respond(self,status,body='',kind='text/html; charset=utf-8',extra=None):
        self.send_response(status)
        self.send_header('Content-Type',kind); self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for k,v in (extra or {}).items(): self.send_header(k,v)
        raw=body.encode();self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def guard(self):
        if not self.authorized(): self.respond(401,'Authentication required','text/plain',{'WWW-Authenticate':'Basic realm="Vlyntro Deploy", charset="UTF-8"'});return False
        return True
    def do_GET(self):
        if not self.guard(): return
        if self.path=='/style.css': return self.respond(200,Path(__file__).with_name('style.css').read_text(),'text/css')
        if self.path!='/': return self.respond(404,'Not found','text/plain')
        try: items,servers,demo=load();error=''
        except Exception: items,servers,demo=[],[],False;error='Inventory unavailable. Check Dokploy connectivity and API configuration.'
        self.respond(200 if not error else 503,render(items,servers,demo,self.csrf(),error))
    def do_POST(self):
        if not self.guard():return
        if self.path!='/lifecycle':return self.respond(404,'Not found','text/plain')
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=4096 or self.headers.get_content_type()!='application/x-www-form-urlencoded':raise ValueError()
            fields=urllib.parse.parse_qs(self.rfile.read(n).decode(),keep_blank_values=True, max_num_fields=8)
            def val(k):
                if len(fields.get(k,[]))!=1: raise ValueError()
                return fields[k][0]
            if not hmac.compare_digest(val('csrf'),self.csrf()):return self.respond(403,'Invalid request token','text/plain')
            items,_,_=load(); id=val('id')
            if id not in {i['id'] for i in items}: raise ValueError()
            update(id,val('state'),val('expires'))
        except Exception:return self.respond(400,'Could not save lifecycle record. Check inputs and inventory connection.','text/plain')
        self.respond(303,'','text/plain',{'Location':'/'})
    def log_message(self,fmt,*args): pass

def main():
    for key in ('ADMIN_PASSWORD','CSRF_SECRET'):
        if len(os.getenv(key,''))<32: raise SystemExit(key+' must be at least 32 characters')
    if os.getenv('DEMO_MODE')!='1' and not all(os.getenv(k) for k in ('DOKPLOY_URL','DOKPLOY_API_KEY')): raise SystemExit('Configure Dokploy or explicitly enable DEMO_MODE=1')
    Path(os.getenv('DB_PATH','data/deploy.db')).parent.mkdir(parents=True,exist_ok=True)
    with db(): pass
    ThreadingHTTPServer((os.getenv('BIND_HOST','127.0.0.1'),int(os.getenv('PORT','8080'))),Handler).serve_forever()
if __name__=='__main__': main()
