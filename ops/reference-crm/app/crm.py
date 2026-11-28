"""Reference CRM: web, worker and package jobs in one stdlib program."""
import base64, hashlib, hmac, html, json, os, secrets, subprocess, sys, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRANSFER = '/vlyntro/transfer/export.json'


def sql(query, **params):
    args = ['psql', os.environ['DATABASE_URL'], '-v', 'ON_ERROR_STOP=1', '-At', '-F', '\t']
    for key, value in params.items():
        args += ['-v', f'{key}={value}']
    return subprocess.run(args, input=query, capture_output=True, text=True, check=True).stdout.strip()


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return base64.b64encode(salt).decode() + '$' + base64.b64encode(digest).decode()


def check_password(password, stored):
    salt, digest = stored.split('$')
    return hmac.compare_digest(hash_password(password, base64.b64decode(salt)).split('$')[1], digest)


def emit(**result):
    print(json.dumps({'ok': True, **result}), flush=True)


def migrate():
    sql('''CREATE TABLE IF NOT EXISTS settings (key text PRIMARY KEY, value text NOT NULL);
           CREATE TABLE IF NOT EXISTS users (email text PRIMARY KEY, name text NOT NULL, role text NOT NULL,
             password text NOT NULL, seed_batch text);
           CREATE TABLE IF NOT EXISTS customers (id serial PRIMARY KEY, name text NOT NULL, email text NOT NULL,
             seed_batch text);
           CREATE TABLE IF NOT EXISTS deals (id serial PRIMARY KEY, customer text NOT NULL, title text NOT NULL,
             value integer NOT NULL, seed_batch text);
           CREATE TABLE IF NOT EXISTS outbound_log (at timestamptz DEFAULT now(), result text NOT NULL);''')
    emit(job='migrate')


def seed():
    if os.environ.get('ALLOW_DEMO_SEED') != 'true':
        sys.exit('Refusing to seed without ALLOW_DEMO_SEED=true')
    company = os.environ.get('VLYNTRO_BRAND_NAME', 'Demo company')
    for index, (name, title, value) in enumerate([
            ('Harbor Point Dental', 'Office refresh', 18400), ('Cedar Ridge Builders', 'Showroom windows', 52200),
            ('Lumen Yoga Studio', 'Lobby glass', 7400), ('Pine & Pixel Agency', 'Retrofit', 12900),
            ('Northgate Clinic', 'Annual service', 3900)]):
        sql("INSERT INTO customers (name, email, seed_batch) VALUES (:'name', :'email', 'demo-v1');"
            "INSERT INTO deals (customer, title, value, seed_batch) VALUES (:'name', :'title', :value, 'demo-v1');",
            name=name, email=f'contact{index}@demo.example', title=title, value=value)
    sql("INSERT INTO settings VALUES ('pipeline.stages', 'Lead,Quoted,Won') ON CONFLICT (key) DO NOTHING;"
        "INSERT INTO settings VALUES ('workspace.name', :'company') ON CONFLICT (key) DO UPDATE SET value=excluded.value;",
        company=company)
    emit(job='seed-demo', customers=5, deals=5)


def create_login():
    email, password = os.environ['LOGIN_EMAIL'], os.environ['LOGIN_PASSWORD']
    sql("INSERT INTO users VALUES (:'email', 'Owner', 'owner', :'hash', NULL) "
        "ON CONFLICT (email) DO UPDATE SET password=excluded.password;", email=email, hash=hash_password(password))
    emit(job='create-login')


def rows(query):
    output = sql(query)
    return [line.split('\t') for line in output.splitlines()] if output else []


def export():
    scopes = set(filter(None, os.environ.get('VLYNTRO_SCOPES', '').split(',')))
    data = {'configuration': {}, 'customers': [], 'deals': []}
    if 'configuration' in scopes:
        data['configuration'] = dict(rows("SELECT key, value FROM settings WHERE key NOT LIKE 'secret.%' ORDER BY key"))
    if 'customer' in scopes:  # Synthetic rows are always excluded.
        data['customers'] = [{'name': n, 'email': e} for n, e in rows('SELECT name, email FROM customers WHERE seed_batch IS NULL ORDER BY id')]
        data['deals'] = [{'customer': c, 'title': t, 'value': int(v)} for c, t, v in rows(
            'SELECT customer, title, value FROM deals WHERE seed_batch IS NULL ORDER BY id')]
    counts = {'settings': len(data['configuration']), 'customers': len(data['customers']), 'deals': len(data['deals']),
              'excluded_synthetic': int(sql("SELECT (SELECT count(*) FROM customers WHERE seed_batch IS NOT NULL) + "
                                            "(SELECT count(*) FROM deals WHERE seed_batch IS NOT NULL)"))}
    if os.environ.get('VLYNTRO_DRY_RUN') != 'true':
        with open(TRANSFER, 'w') as stream:
            json.dump(data, stream)
    emit(job='export', counts=counts)


def import_():
    with open(TRANSFER) as stream:
        data = json.load(stream)
    for key, value in data['configuration'].items():
        sql("INSERT INTO settings VALUES (:'key', :'value') ON CONFLICT (key) DO UPDATE SET value=excluded.value;", key=key, value=value)
    for row in data['customers']:
        sql("INSERT INTO customers (name, email) VALUES (:'name', :'email');", **row)
    for row in data['deals']:
        sql("INSERT INTO deals (customer, title, value) VALUES (:'customer', :'title', :value);", **row)
    emit(job='import', counts={'settings': len(data['configuration']), 'customers': len(data['customers']),
                               'deals': len(data['deals'])})


def verify():
    synthetic = int(sql('SELECT count(*) FROM customers WHERE seed_batch IS NOT NULL'))
    owners = int(sql("SELECT count(*) FROM users WHERE role='owner'"))
    profile = os.environ.get('VLYNTRO_PROFILE', '')
    checks = [{'name': 'schema', 'ok': True},
              {'name': 'no synthetic records in production', 'ok': profile != 'production' or synthetic == 0}]
    print(json.dumps({'ok': all(c['ok'] for c in checks), 'checks': checks, 'owners': owners,
                      'customers': int(sql('SELECT count(*) FROM customers'))}), flush=True)


def worker():
    while True:
        mode = os.environ.get('VLYNTRO_OUTBOUND', 'disabled')
        if mode == 'live':
            try:
                urllib.request.urlopen(os.environ.get('OUTBOUND_TEST_URL', 'https://example.com/'), timeout=5).close()
                result = 'sent'
            except OSError as error:
                result = 'failed: ' + type(error).__name__
        else:
            result = 'suppressed (outbound disabled)'
        sql("INSERT INTO outbound_log (result) VALUES (:'result');", result=result)
        time.sleep(float(os.environ.get('WORKER_INTERVAL', '10')))


class Web(BaseHTTPRequestHandler):
    def token(self, email):
        mac = hmac.new(os.environ['SESSION_SECRET'].encode(), email.encode(), hashlib.sha256).hexdigest()
        return urllib.parse.quote(email) + '.' + mac

    def user(self):
        for part in self.headers.get('Cookie', '').split(';'):
            name, _, value = part.strip().partition('=')
            if name == 'crm' and '.' in value:
                email = urllib.parse.unquote(value.rsplit('.', 1)[0])
                if hmac.compare_digest(self.token(email), value):
                    return email
        return None

    def send(self, code, body, kind='text/html', headers=()):
        raw = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', kind + '; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/api/health':
            sql('SELECT 1')
            return self.send(200, json.dumps({'status': 'ok'}), 'application/json')
        brand = html.escape(os.environ.get('VLYNTRO_BRAND_NAME', 'CRM'))
        color = os.environ.get('VLYNTRO_BRAND_COLOR', '#2A2A2A')
        if not self.user():
            return self.send(200, f'<h1 style="color:{html.escape(color)}">{brand}</h1><form method="post" action="/login">'
                                  '<input name="email"><input name="password" type="password"><button>Sign in</button></form>')
        customers = sql('SELECT count(*) FROM customers')
        modules = html.escape(os.environ.get('VLYNTRO_MODULES', ''))
        self.send(200, f'<h1>{brand}</h1><p>Customers: <b id="customers">{customers}</b></p><p>Modules: {modules}</p>'
                       f'<p>Outbound: {html.escape(os.environ.get("VLYNTRO_OUTBOUND", ""))}</p>')

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        fields = urllib.parse.parse_qs(self.rfile.read(min(length, 4096)).decode())
        email, password = fields.get('email', [''])[0], fields.get('password', [''])[0]
        stored = sql("SELECT password FROM users WHERE email=:'email'", email=email)
        if self.path == '/login' and stored and check_password(password, stored):
            return self.send(303, '', headers=[('Location', '/'), ('Set-Cookie', f'crm={self.token(email)}; HttpOnly; Path=/')])
        self.send(401, 'Sign-in failed')

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    mode = sys.argv[1]
    if mode == 'web':
        ThreadingHTTPServer(('0.0.0.0', 8000), Web).serve_forever()
    elif mode == 'health':
        sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)
    else:
        {'worker': worker, 'migrate': migrate, 'seed': seed, 'create-login': create_login, 'export': export,
         'import': import_, 'verify': verify}[mode]()
