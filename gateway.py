"""Stateless HTTP relay from agents and CI to the controller's agent socket.

Served on a separate Cloudflare Access application that allows only service
tokens. The gateway re-verifies the Access assertion and the token's client
ID, enforces per-route size limits and forwards the body unchanged. It holds
no state and no keys: agent envelopes and GitHub OIDC tokens are verified by
the controller.
"""
import base64
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from access import ASSERTION_HEADER, TEAM

ROUTES = {'/v1/agent': ('agent', 'envelope', 24 * 1024 * 1024),
          '/v1/enroll': ('enroll', 'request', 64 * 1024),
          '/v1/release': ('external:release', 'request', 64 * 1024),
          '/v1/crm-events': ('external:crm-event', 'raw', 64 * 1024)}
REPLY_LIMIT = 24 * 1024 * 1024
CLIENT_ID = re.compile(r'[A-Za-z0-9._-]{8,128}')


class ServiceTokens:
    """Verify Cloudflare Access assertions issued for service tokens."""

    def __init__(self, team, audience, clients, keys=None):
        import jwt

        if not TEAM.fullmatch(team) or not re.fullmatch('[a-f0-9]{64}', audience):
            raise ValueError('Set the Zero Trust team and the agents application AUD')
        self.clients = frozenset(item.strip() for item in clients.split(',') if item.strip())
        if not self.clients or any(not CLIENT_ID.fullmatch(item) for item in self.clients):
            raise ValueError('List the allowed service token client IDs')
        self.issuer = f'https://{team}.cloudflareaccess.com'
        self.audience = audience
        self.keys = keys or jwt.PyJWKClient(self.issuer + '/cdn-cgi/access/certs', timeout=2)

    def client(self, assertion):
        import jwt

        if not isinstance(assertion, str) or not 0 < len(assertion) <= 8192:
            return None
        try:
            if jwt.get_unverified_header(assertion).get('alg') != 'RS256':
                return None
            key = self.keys.get_signing_key_from_jwt(assertion).key
            claims = jwt.decode(assertion, key, algorithms=['RS256'], audience=self.audience, issuer=self.issuer,
                                options={'require': ['iss', 'aud', 'exp', 'iat', 'common_name']})
            if claims.get('type') == 'app' and claims['common_name'] in self.clients:
                return claims['common_name']
        except (jwt.PyJWTError, TypeError, AttributeError, OSError, ValueError, KeyError):
            pass
        return None


def forward(path, message):
    data = json.dumps(message).encode() + b'\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(45)
        conn.connect(path)
        conn.sendall(data)
        with conn.makefile('rb') as stream:
            line = stream.readline(REPLY_LIMIT + 1)
    if not line.endswith(b'\n'):
        raise OSError('Invalid controller reply')
    return json.loads(line)


class Handler(BaseHTTPRequestHandler):
    timeout = 60
    tokens = None
    socket_path = ''
    server_version = 'VlyntroGateway'
    sys_version = ''

    def reply(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == '/healthz':
            return self.reply(200, {'ok': True})
        self.reply(404, {'error': 'Not found'})

    def do_POST(self):
        route = ROUTES.get(self.path)
        if route is None:
            return self.reply(404, {'error': 'Not found'})
        if self.tokens is not None:
            values = self.headers.get_all(ASSERTION_HEADER, [])
            if len(values) != 1 or not self.tokens.client(values[0]):
                return self.reply(403, {'error': 'Service token required'})
        kind, key, limit = route
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            length = -1
        if (not 0 < length <= limit or self.headers.get('Transfer-Encoding')
                or len(self.headers.get_all('Content-Length', [])) != 1
                or self.headers.get_content_type() != 'application/json'):
            return self.reply(400, {'error': 'Invalid request'})
        raw = self.rfile.read(length)
        if key == 'raw':
            # Signed webhooks are verified over the exact bytes, so they are forwarded unparsed.
            message = {'type': kind, 'raw': base64.b64encode(raw).decode(),
                       'signature': self.headers.get('Vlyntro-Signature', '')[:300]}
        else:
            try:
                message = {'type': kind, key: json.loads(raw)}
            except ValueError:
                return self.reply(400, {'error': 'Invalid JSON'})
        if kind == 'external:release':
            authorization = self.headers.get('Authorization', '')
            message['token'] = authorization[7:] if authorization.startswith('Bearer ') else ''
        try:
            response = forward(self.socket_path, message)
        except (OSError, ValueError):
            return self.reply(503, {'error': 'Controller unavailable'})
        if 'result' in response:
            return self.reply(200, response)
        self.reply(403 if response.get('error') == 'Rejected' else 409, {'error': str(response.get('error', 'Rejected'))[:300]})

    def log_message(self, fmt, *args):
        pass


def main():
    Handler.socket_path = os.environ['GATEWAY_CONTROLLER_SOCKET']
    if os.getenv('GATEWAY_EDGE_VERIFICATION', 'required') == 'required':
        Handler.tokens = ServiceTokens(os.environ.get('GATEWAY_ACCESS_TEAM', ''), os.environ.get('GATEWAY_ACCESS_AUDIENCE', ''),
                                       os.environ.get('GATEWAY_SERVICE_TOKENS', ''))
    elif os.getenv('GATEWAY_EDGE_VERIFICATION') != 'disabled-for-isolated-testing':
        raise SystemExit('GATEWAY_EDGE_VERIFICATION must be "required"')
    with ThreadingHTTPServer((os.getenv('BIND_HOST', '127.0.0.1'), int(os.getenv('PORT', '8081'))), Handler) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
