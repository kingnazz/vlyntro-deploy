"""Registrar for the Vlyntro backup server on the Synology NAS.

Runs inside the rest-server image and supervises two rest-server listeners over one data directory:

- :8000 append-only, private repositories. Each customer server authenticates as its own user and can
  only reach /<user>/...; it can add snapshots but never delete or overwrite anything.
- :8001 maintenance. Its own user file holds only the controller's maintenance account, which may run
  forget, prune and check. Reachable from the controller only (Tailscale rules and the DSM firewall).

The registrar itself (:8002) accepts requests signed by the pinned controller key to add, rotate or
disable server accounts and to report storage use. It never deletes repository data. User files are
replaced atomically and the matching listener is sent SIGHUP: rest-server stops watching a file that is
replaced by rename, and SIGHUP makes it reload and watch the new one.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import protocol

DOMAIN = b'vlyntro-backup-registrar-v1\n'
USER = re.compile(r'[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])')
PASSWORD = re.compile(r'[A-Za-z0-9_-]{32,128}')
RESERVED = {'maintenance', 'admin', 'root', 'controller'}
OPERATIONS = {'ensure-user', 'disable-user', 'ensure-maintenance', 'usage', 'health'}
REQUEST_KEYS = {'v', 'operation', 'args', 'seq', 'ts', 'nonce', 'sig'}
MAX_BODY = 16 * 1024
USAGE_CACHE = 600


class RegistrarError(Exception):
    pass


# Requests (built by the controller, verified by the registrar) ------------------------------------

def sign_request(identity, operation, args, now=None):
    """seq is microseconds since the epoch, so the controller needs no stored counter."""
    request = {'v': 1, 'operation': operation, 'args': args, 'seq': time.time_ns() // 1000,
               'ts': int(now if now is not None else time.time()), 'nonce': secrets.token_hex(16)}
    request['sig'] = identity.signature(DOMAIN, request)
    return request


def verify_request(request, controller_key, last_seq, now=None):
    now = int(now if now is not None else time.time())
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS or request['v'] != 1:
        raise RegistrarError('Invalid request')
    if request['operation'] not in OPERATIONS or not isinstance(request['args'], dict):
        raise RegistrarError('Unknown operation')
    if type(request['seq']) is not int or request['seq'] <= last_seq:
        raise RegistrarError('Replayed or out-of-order request')
    if type(request['ts']) is not int or abs(request['ts'] - now) > protocol.CLOCK_SKEW:
        raise RegistrarError('Request outside the accepted time window')
    try:
        protocol.verify_signature(controller_key, DOMAIN, {k: v for k, v in request.items() if k != 'sig'}, request['sig'])
    except protocol.ProtocolError as error:
        raise RegistrarError('Signature verification failed') from error
    return request


# User files -------------------------------------------------------------------------------------

def hash_password(user, password):
    """bcrypt through the image's htpasswd (password on stdin, never in argv); {SHA} only without it.

    Passwords are random and at least 32 characters, so either hash resists guessing."""
    tool = shutil.which('htpasswd')
    if tool:
        line = subprocess.run([tool, '-niB', '-C', '10', user], input=password + '\n', capture_output=True, text=True,
                              timeout=30, check=True).stdout.strip()
        if not line.startswith(user + ':$2'):
            raise RegistrarError('htpasswd did not return a bcrypt hash')
        return line.split(':', 1)[1]
    return '{SHA}' + base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()


def read_users(path):
    users = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if ':' in line and not line.startswith('#'):
                name, value = line.split(':', 1)
                users[name] = value
    return users


def write_users(path, users):
    temporary = path.with_name(path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    os.fchmod(fd, 0o640)  # Exactly 0640 whatever the umask (the CI worker runs with 0077).
    with os.fdopen(fd, 'w') as stream:
        stream.write(''.join(f'{name}:{value}\n' for name, value in sorted(users.items())))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


# Registrar --------------------------------------------------------------------------------------

class Registrar:
    def __init__(self, config, data, controller_key, reload=None, hasher=hash_password):
        self.config, self.data = Path(config), Path(data)
        self.controller_key = controller_key
        self.reload = reload or (lambda listener: None)
        self.hasher = hasher
        self.lock = threading.Lock()
        self.servers_file = self.config / 'servers.htpasswd'
        self.maintenance_file = self.config / 'maintenance.htpasswd'
        self.state_file = self.config / 'registrar-state.json'
        self._usage = (0, None)
        for path in (self.servers_file, self.maintenance_file):
            if not path.exists():
                write_users(path, {})

    def last_seq(self):
        return json.loads(self.state_file.read_text()).get('seq', 0) if self.state_file.exists() else 0

    def handle(self, request, now=None):
        with self.lock:
            request = verify_request(request, self.controller_key, self.last_seq(), now)
            temporary = self.state_file.with_name('registrar-state.json.tmp')
            temporary.write_text(json.dumps({'seq': request['seq']}))
            os.replace(temporary, self.state_file)
            operation, args = request['operation'], request['args']
            if operation != 'usage':
                return self.mutate(operation, args)
        # Measuring walks every repository; it runs outside the lock so account changes never wait for it.
        return self.usage(fresh=bool(args.get('fresh')))

    def mutate(self, operation, args):
        """Account changes (called with the lock held)."""
        if operation == 'ensure-user':
            return self.ensure_user(args)
        if operation == 'disable-user':
            return self.disable_user(args)
        if operation == 'ensure-maintenance':
            return self.ensure_maintenance(args)
        return {'ok': True, 'users': len(read_users(self.servers_file))}

    @staticmethod
    def _user(args):
        user = args.get('user')
        if not isinstance(user, str) or not USER.fullmatch(user) or user in RESERVED:
            raise RegistrarError('Invalid repository user name')
        return user

    @staticmethod
    def _password(args):
        password = args.get('password')
        if not isinstance(password, str) or not PASSWORD.fullmatch(password):
            raise RegistrarError('Passwords must be 32 to 128 random URL-safe characters')
        return password

    def ensure_user(self, args):
        """Add a server account, or rotate its password. The repository data is untouched either way."""
        user, password = self._user(args), self._password(args)
        users = read_users(self.servers_file)
        created = user not in users
        users[user] = self.hasher(user, password)
        write_users(self.servers_file, users)
        (self.data / user).mkdir(mode=0o750, exist_ok=True)
        self.reload('servers')
        return {'user': user, 'created': created}

    def disable_user(self, args):
        """Lock an account out (for example a compromised or retired server). Its backups stay."""
        user = self._user(args)
        users = read_users(self.servers_file)
        if user not in users:
            raise RegistrarError('Unknown repository user')
        users[user] = f'!disabled-{int(time.time())}'
        write_users(self.servers_file, users)
        self.reload('servers')
        return {'user': user, 'disabled': True}

    def ensure_maintenance(self, args):
        write_users(self.maintenance_file, {'maintenance': self.hasher('maintenance', self._password(args))})
        self.reload('maintenance')
        return {'user': 'maintenance'}

    def usage(self, fresh=False):
        at, cached = self._usage
        # A fresh measurement at most once a minute, however often it is asked for.
        if cached is not None and time.time() - at < (60 if fresh else USAGE_CACHE):
            return cached
        disk = os.statvfs(self.data)
        repositories = {}
        for entry in os.scandir(self.data):
            if entry.is_dir(follow_symlinks=False) and USER.fullmatch(entry.name):
                total = 0
                for root, _, names in os.walk(entry.path):
                    total += sum(os.lstat(os.path.join(root, name)).st_size for name in names)
                repositories[entry.name] = total
        result = {'total': disk.f_blocks * disk.f_frsize, 'free': disk.f_bavail * disk.f_frsize,
                  'repositories': repositories, 'measured': int(time.time())}
        self._usage = (time.time(), result)
        return result


# Supervision and HTTP ---------------------------------------------------------------------------

class Listeners:
    """Two rest-server children that are restarted if they exit and reloaded on request."""

    def __init__(self, config, data, tls=None, binary='rest-server', extra=()):
        self.commands = {}
        tls_args = ['--tls', '--tls-cert', tls[0], '--tls-key', tls[1]] if tls else []
        self.commands['servers'] = [binary, '--path', str(data), '--listen', ':8000', '--append-only', '--private-repos',
                                    '--htpasswd-file', str(Path(config) / 'servers.htpasswd'), *tls_args, *extra]
        self.commands['maintenance'] = [binary, '--path', str(data), '--listen', ':8001',
                                        '--htpasswd-file', str(Path(config) / 'maintenance.htpasswd'), *tls_args]
        self.children = {}
        self.stopping = False

    def start(self):
        for name, command in self.commands.items():
            self.children[name] = subprocess.Popen(command)
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self):
        while not self.stopping:
            for name, child in list(self.children.items()):
                if child.poll() is not None and not self.stopping:
                    print(f'registrar: {name} listener exited with {child.returncode}; restarting', flush=True)
                    self.children[name] = subprocess.Popen(self.commands[name])
            time.sleep(2)

    def reload(self, name):
        child = self.children.get(name)
        if child and child.poll() is None:
            child.send_signal(signal.SIGHUP)

    def stop(self):
        self.stopping = True
        for child in self.children.values():
            child.terminate()


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # Failed handshakes and dropped peers are expected on a network-facing port.


def handler_for(registrar):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'VlyntroRegistrar'
        sys_version = ''
        timeout = 30  # An idle or slow peer is dropped instead of holding a thread.

        def setup(self):
            self.request.settimeout(self.timeout)
            if isinstance(self.request, ssl.SSLSocket):
                self.request.do_handshake()  # In this connection's thread, never in the accept loop.
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != '/v1/registrar':
                return self.reply(404, {'error': 'Not found'})
            length = int(self.headers.get('Content-Length') or 0)
            if not 0 < length <= MAX_BODY:
                return self.reply(413, {'error': 'Request too large'})
            try:
                result = registrar.handle(json.loads(self.rfile.read(length)))
            except (RegistrarError, ValueError) as error:
                return self.reply(403, {'error': str(error)})
            except (OSError, subprocess.SubprocessError):
                return self.reply(500, {'error': 'The registrar could not complete the request'})
            self.reply(200, {'result': result})

        def do_GET(self):
            self.reply(404, {'error': 'Not found'})
    return Handler


def serve(argv=None):
    parser = argparse.ArgumentParser(description='Vlyntro backup registrar')
    parser.add_argument('--config', default='/config')
    parser.add_argument('--data', default='/data')
    parser.add_argument('--controller-key-file', default='/trust/controller.pub')
    parser.add_argument('--tls-cert')
    parser.add_argument('--tls-key')
    parser.add_argument('--listen', default='0.0.0.0:8002')
    args = parser.parse_args(argv)
    key = Path(args.controller_key_file).read_text().strip()
    protocol.unb64(key, 32)  # Refuse to start with a malformed pinned key.
    tls = (args.tls_cert, args.tls_key) if args.tls_cert and args.tls_key else None
    listeners = Listeners(args.config, args.data, tls)
    registrar = Registrar(args.config, args.data, key, reload=listeners.reload)
    listeners.start()
    host, port = args.listen.rsplit(':', 1)
    server = QuietServer((host, int(port)), handler_for(registrar))
    if tls:
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(*tls)
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    signal.signal(signal.SIGTERM, lambda *_: (listeners.stop(), sys.exit(0)))
    print(f'registrar: controller {protocol.fingerprint(key)}; listeners on 8000 (servers) and 8001 (maintenance)', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    serve()
