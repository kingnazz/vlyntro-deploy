"""Reference downloads service for a desktop app site (the shape bot.vlyntro.com needs). Standard library only.

* ``GET /`` and ``/assets/...``: a small public website from ``WWW_DIR``.
* ``GET /updates/<channel>/<file>``: the electron-updater "generic" feed (``latest.yml``, ``latest-mac.yml``,
  ``latest-linux.yml``, installers, ``.blockmap``) for the channel's current release. Requires
  ``Authorization: Bearer <download token>`` (electron-updater ``requestHeaders``). Bytes are served unmodified,
  with single and multiple byte ranges for differential updates.
* ``POST /api/link``: with a download token, a signed link to one release file that expires after five minutes,
  for a browser download button.
* ``GET /d/<version>/<file>?expires=&signature=``: the signed link.
* ``PUT /publish/<version>/<file>``: the Mac Studio release job uploads a signed installer or feed file. Requires the
  separate publish token. Files are immutable once written.
* ``POST /publish/<version>/promote`` ``{"channel": "stable"}``: checks every file each feed names against its sha512
  and size, then switches the channel atomically. ``POST /publish/rollback`` ``{"channel", "version"}`` switches back
  to a release the channel had before.

Code signing happens in the build (Authenticode, Apple notarization). This service never alters a file, so the
signature and the feed's sha512 stay valid end to end. Tokens are configured as SHA-256 hashes only.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ +-]{0,159}')
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]{1,40})?')
CHANNEL = re.compile(r'[a-z][a-z0-9-]{0,31}')
FEED = re.compile(r'latest(?:-mac|-linux|-linux-arm64)?\.yml|[a-z][a-z0-9-]{0,31}(?:-mac|-linux|-linux-arm64)?\.yml')
MAX_UPLOAD = int(os.environ.get('MAX_UPLOAD_BYTES', str(2 * 1024 ** 3)))
LINK_LIFETIME = 300
CHUNK = 1024 * 1024
TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
         '.svg': 'image/svg+xml', '.png': 'image/png', '.ico': 'image/x-icon', '.woff2': 'font/woff2',
         '.yml': 'text/yaml; charset=utf-8', '.json': 'application/json'}


def token_hashes(value):
    hashes = {item.strip().lower() for item in (value or '').split(',') if item.strip()}
    if any(not re.fullmatch(r'[a-f0-9]{64}', item) for item in hashes):
        raise SystemExit('Token hashes must be SHA-256 hex values')
    return hashes


def feed_entries(text):
    """The files a feed names, with their sha512 and size: enough of electron-builder's YAML, nothing more."""
    entries, current, top = [], None, {}
    for raw in text.splitlines():
        line = raw.rstrip()
        match = re.fullmatch(r'\s*-\s+url:\s*(.+)', line)
        if match:
            current = {'url': match.group(1).strip().strip('\'"')}
            entries.append(current)
            continue
        match = re.fullmatch(r'(\s*)(path|sha512|size|version):\s*(.+)', line)
        if not match:
            continue
        indent, key, value = len(match.group(1)), match.group(2), match.group(3).strip().strip('\'"')
        if indent and current is not None and key in ('sha512', 'size'):
            current[key] = value
        elif not indent:
            top[key] = value
            current = None
    if 'path' in top and not any(entry['url'] == top['path'] for entry in entries):
        entries.append({'url': top['path'], 'sha512': top.get('sha512', ''), 'size': top.get('size')})
    return top.get('version', ''), entries


class Store:
    def __init__(self, root):
        self.root = Path(root)
        (self.root / 'releases').mkdir(parents=True, exist_ok=True)
        (self.root / 'channels').mkdir(exist_ok=True)

    def file(self, version, name):
        if not VERSION.fullmatch(version) or not NAME.fullmatch(name) or name in ('.', '..'):
            return None
        return self.root / 'releases' / version / name

    def channel(self, channel):
        path = self.root / 'channels' / f'{channel}.json'
        return json.loads(path.read_text()) if CHANNEL.fullmatch(channel) and path.exists() else None

    def write_channel(self, channel, record):
        target = self.root / 'channels' / f'{channel}.json'
        with tempfile.NamedTemporaryFile('w', dir=target.parent, delete=False) as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, target)  # Atomic: clients see the old release or the new one, never a mix.

    def save(self, version, name, stream, length):
        target = self.file(version, name)
        if target is None:
            raise ValueError('Use a release version like 1.2.3 and a plain file name')
        if target.exists():
            raise FileExistsError(f'{version}/{name} is already published and cannot change')
        target.parent.mkdir(exist_ok=True)
        digest, remaining = hashlib.sha512(), length
        with tempfile.NamedTemporaryFile('wb', dir=target.parent, prefix='.upload-', delete=False) as handle:
            try:
                while remaining:
                    chunk = stream.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ValueError('The upload ended early')
                    handle.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                os.unlink(handle.name)
                raise
        os.link(handle.name, target)  # Fails if the name appeared meanwhile; never overwrites.
        os.unlink(handle.name)
        return base64.b64encode(digest.digest()).decode()

    def verify(self, version):
        """Every feed in the release must name only files present here, with matching sha512 and size."""
        directory = self.root / 'releases' / version
        feeds = sorted(path for path in directory.glob('*.yml') if FEED.fullmatch(path.name)) if directory.is_dir() else []
        if not feeds:
            raise ValueError('The release has no update feed (latest.yml, latest-mac.yml or latest-linux.yml)')
        checked = []
        for feed in feeds:
            declared, entries = feed_entries(feed.read_text())
            if declared != version or not entries:
                raise ValueError(f'{feed.name} must declare version {version} and at least one file')
            for entry in entries:
                path = self.file(version, entry['url'])
                if path is None or not path.is_file():
                    raise ValueError(f'{feed.name} names {entry["url"]}, which is not uploaded')
                digest = hashlib.sha512()
                with path.open('rb') as handle:
                    for chunk in iter(lambda: handle.read(CHUNK), b''):
                        digest.update(chunk)
                if not hmac.compare_digest(base64.b64encode(digest.digest()).decode(), entry.get('sha512', '')):
                    raise ValueError(f'{entry["url"]} does not match the sha512 in {feed.name}')
                if entry.get('size') is not None and str(path.stat().st_size) != str(entry['size']):
                    raise ValueError(f'{entry["url"]} does not match the size in {feed.name}')
                checked.append(entry['url'])
        return checked


class Handler(BaseHTTPRequestHandler):
    server_version = 'downloads'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    # Configuration is attached by serve().
    store = None
    download_tokens = frozenset()
    publish_tokens = frozenset()
    link_key = b''
    www = None

    def log_message(self, fmt, *args):  # No tokens or query strings in logs.
        print(f'{self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ""}', flush=True)

    def bearer(self, allowed):
        header = self.headers.get('Authorization', '')
        if not header.startswith('Bearer ') or len(header) > 600:
            return False
        presented = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        return any(hmac.compare_digest(presented, item) for item in allowed)

    def reply(self, status, body=b'', content_type='text/plain; charset=utf-8', headers=None):
        if isinstance(body, str):
            body = body.encode()
        if self.command in ('PUT', 'POST') and status >= 400:
            # A refused upload may not have been read; never parse its remainder as another request.
            self.close_connection = True
            headers = {**(headers or {}), 'Connection': 'close'}
        self.send_response(status)
        for key, value in {'Content-Type': content_type, 'Content-Length': str(len(body)),
                           'X-Content-Type-Options': 'nosniff', **(headers or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def json(self, status, value):
        self.reply(status, json.dumps(value), 'application/json', {'Cache-Control': 'no-store'})

    def denied(self):
        self.reply(401, 'A valid token is required.', headers={'WWW-Authenticate': 'Bearer'})

    def body(self, limit):
        length = self.headers.get('Content-Length', '')
        if not length.isdigit() or int(length) > limit:
            raise ValueError('Send a Content-Length within the limit')
        return int(length)

    # Reading -------------------------------------------------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        if path == '/health':
            return self.json(200, {'status': 'ok'})
        segments = path.strip('/').split('/')
        if segments[0] == 'updates' and len(segments) == 3:
            if not self.bearer(self.download_tokens):
                return self.denied()
            record = self.store.channel(segments[1])
            target = self.store.file(record['version'], segments[2]) if record else None
            return self.send_file(target, feed=bool(FEED.fullmatch(segments[2])))
        if segments[0] == 'd' and len(segments) == 3:
            query = parse_qs(parts.query)
            expires = (query.get('expires') or ['0'])[0]
            signature = (query.get('signature') or [''])[0]
            expected = self.sign(segments[1], segments[2], expires)
            if not expires.isdigit() or int(expires) < time.time() or not hmac.compare_digest(signature, expected):
                return self.reply(403, 'This download link has expired. Request a new one.')
            return self.send_file(self.store.file(segments[1], segments[2]), feed=False, attachment=True)
        return self.send_site(path)

    def send_site(self, path):
        relative = 'index.html' if path in ('', '/') else path.lstrip('/')
        target = (self.www / relative).resolve()
        if not target.is_relative_to(self.www) or not target.is_file():
            return self.reply(404, 'Not found')
        self.reply(200, target.read_bytes(), TYPES.get(target.suffix, 'application/octet-stream'),
                   {'Cache-Control': 'no-cache', 'Referrer-Policy': 'no-referrer',
                    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'"})

    def send_file(self, target, feed, attachment=False):
        if target is None or not target.is_file():
            return self.reply(404, 'Not found')
        size = target.stat().st_size
        etag = '"' + hashlib.sha256(f'{target.parent.name}/{target.name}/{size}'.encode()).hexdigest()[:32] + '"'
        headers = {'Accept-Ranges': 'bytes', 'ETag': etag,
                   # Feeds change when a channel switches; release files never change.
                   'Cache-Control': 'no-store' if feed else 'private, max-age=31536000, immutable'}
        if attachment:
            headers['Content-Disposition'] = f'attachment; filename="{target.name}"'
        content_type = TYPES['.yml'] if feed else 'application/octet-stream'
        ranges = self.ranges(size) if not feed else None
        if ranges == 'invalid':
            return self.reply(416, b'', headers={'Content-Range': f'bytes */{size}'})
        with target.open('rb') as handle:
            if not ranges:
                self.send_response(200)
                for key, value in {**headers, 'Content-Type': content_type, 'Content-Length': str(size),
                                   'X-Content-Type-Options': 'nosniff'}.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != 'HEAD':
                    self.copy(handle, 0, size)
                return
            if len(ranges) == 1:
                start, end = ranges[0]
                self.send_response(206)
                for key, value in {**headers, 'Content-Type': content_type, 'Content-Length': str(end - start + 1),
                                   'Content-Range': f'bytes {start}-{end}/{size}'}.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != 'HEAD':
                    self.copy(handle, start, end - start + 1)
                return
            # Several ranges: multipart/byteranges, as electron-updater's differential downloader requests.
            boundary = secrets.token_hex(16)
            heads = [f'\r\n--{boundary}\r\nContent-Type: {content_type}\r\nContent-Range: bytes {start}-{end}/{size}\r\n\r\n'.encode()
                     for start, end in ranges]
            tail = f'\r\n--{boundary}--\r\n'.encode()
            length = sum(len(head) + end - start + 1 for head, (start, end) in zip(heads, ranges)) + len(tail)
            self.send_response(206)
            for key, value in {**headers, 'Content-Type': f'multipart/byteranges; boundary={boundary}',
                               'Content-Length': str(length)}.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != 'HEAD':
                for head, (start, end) in zip(heads, ranges):
                    self.wfile.write(head)
                    self.copy(handle, start, end - start + 1)
                self.wfile.write(tail)

    def ranges(self, size):
        header = self.headers.get('Range', '')
        if not header:
            return None
        if not header.startswith('bytes=') or size == 0:
            return 'invalid'
        result = []
        for item in header[6:].split(','):
            match = re.fullmatch(r'\s*(\d*)-(\d*)\s*', item)
            if not match or match.groups() == ('', ''):
                return 'invalid'
            first, last = match.groups()
            if first:
                start, end = int(first), min(int(last), size - 1) if last else size - 1
            else:
                start, end = max(size - int(last), 0), size - 1
            if start > end or start >= size:
                return 'invalid'
            result.append((start, end))
        return result if len(result) <= 200 else 'invalid'

    def copy(self, handle, start, length):
        handle.seek(start)
        while length:
            chunk = handle.read(min(CHUNK, length))
            if not chunk:
                break
            self.wfile.write(chunk)
            length -= len(chunk)

    def sign(self, version, name, expires):
        message = f'{version}/{name}/{expires}'.encode()
        return hmac.new(self.link_key, message, hashlib.sha256).hexdigest()

    # Writing -------------------------------------------------------------------------------------------------

    def do_PUT(self):
        segments = unquote(urlsplit(self.path).path).strip('/').split('/')
        if segments[0] != 'publish' or len(segments) != 3:
            return self.reply(404, 'Not found')
        if not self.bearer(self.publish_tokens):
            return self.denied()
        try:
            digest = self.store.save(segments[1], segments[2], self.rfile, self.body(MAX_UPLOAD))
        except FileExistsError as error:
            return self.json(409, {'error': str(error)})
        except ValueError as error:
            self.close_connection = True
            return self.json(400, {'error': str(error)})
        self.json(201, {'version': segments[1], 'file': segments[2], 'sha512': digest})

    def do_POST(self):
        segments = urlsplit(self.path).path.strip('/').split('/')
        try:
            request = json.loads(self.rfile.read(self.body(4096)) or b'{}')
            if not isinstance(request, dict):
                raise ValueError('Send a JSON object')
        except ValueError as error:
            self.close_connection = True
            return self.json(400, {'error': str(error)})
        if segments == ['api', 'link']:
            if not self.bearer(self.download_tokens):
                return self.denied()
            version, name = str(request.get('version', '')), str(request.get('file', ''))
            target = self.store.file(version, name)
            if target is None or not target.is_file() or FEED.fullmatch(name):
                return self.json(404, {'error': 'No such release file'})
            expires = str(int(time.time()) + LINK_LIFETIME)
            return self.json(200, {'url': f'/d/{version}/{name}?expires={expires}&signature={self.sign(version, name, expires)}',
                                   'expires': int(expires)})
        if segments[0] != 'publish' or not self.bearer(self.publish_tokens):
            return self.denied() if segments[0] == 'publish' else self.reply(404, 'Not found')
        channel = str(request.get('channel', ''))
        if not CHANNEL.fullmatch(channel):
            return self.json(400, {'error': 'Name the channel, for example stable'})
        current = self.store.channel(channel) or {'version': '', 'history': []}
        if len(segments) == 3 and segments[2] == 'promote':
            version = segments[1]
            if not VERSION.fullmatch(version):
                return self.json(400, {'error': 'Use a release version like 1.2.3'})
            try:
                files = self.store.verify(version)
            except ValueError as error:
                return self.json(409, {'error': str(error)})
        elif segments == ['publish', 'rollback']:
            version = str(request.get('version', ''))
            if version not in current['history'] or version == current['version']:
                return self.json(409, {'error': 'Roll back only to a release this channel served before'})
            try:
                files = self.store.verify(version)
            except ValueError as error:
                return self.json(409, {'error': str(error)})
        else:
            return self.reply(404, 'Not found')
        history = [item for item in current['history'] if item != version] + [version]
        self.store.write_channel(channel, {'version': version, 'previous': current['version'], 'history': history[-20:],
                                           'at': int(time.time())})
        self.json(200, {'channel': channel, 'version': version, 'previous': current['version'], 'verified': files})


def serve(root, www, download_tokens, publish_tokens, link_key, address=('0.0.0.0', 8080)):
    handler = type('ConfiguredHandler', (Handler,), {
        'store': Store(root), 'www': Path(www).resolve(), 'download_tokens': frozenset(download_tokens),
        'publish_tokens': frozenset(publish_tokens), 'link_key': link_key})
    if handler.download_tokens & handler.publish_tokens:
        raise SystemExit('Download and publish tokens must differ')
    return ThreadingHTTPServer(address, handler)


if __name__ == '__main__':
    key = os.environ.get('LINK_SECRET', '')
    if not re.fullmatch(r'[a-f0-9]{64}', key):
        raise SystemExit('Set LINK_SECRET to 64 hex characters')
    server = serve(os.environ.get('DATA_DIR', '/data'), os.environ.get('WWW_DIR', '/app/www'),
                   token_hashes(os.environ.get('DOWNLOAD_TOKEN_SHA256')), token_hashes(os.environ.get('PUBLISH_TOKEN_SHA256')),
                   bytes.fromhex(key), ('0.0.0.0', int(os.environ.get('PORT', '8080'))))
    server.serve_forever()
