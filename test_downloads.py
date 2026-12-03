"""Reference downloads service: token scopes, immutable uploads, verified promotion, rollback and byte ranges."""
import base64
import hashlib
import http.client
import importlib.util
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent / 'ops' / 'reference-downloads'
spec = importlib.util.spec_from_file_location('downloads_server', ROOT / 'server.py')
downloads = importlib.util.module_from_spec(spec)
spec.loader.exec_module(downloads)

DOWNLOAD, PUBLISH = 'download-' + 'd' * 40, 'publish-' + 'p' * 40
digest = lambda token: hashlib.sha256(token.encode()).hexdigest()
INSTALLER = bytes(range(256)) * 4096  # 1 MiB of known bytes.


def feed(version, name, data, size=True):
    sha = base64.b64encode(hashlib.sha512(data).digest()).decode()
    return (f'version: {version}\nfiles:\n  - url: {name}\n    sha512: {sha}\n' + (f'    size: {len(data)}\n' if size else '')
            + f"path: {name}\nsha512: {sha}\nreleaseDate: '2026-12-03T00:00:00.000Z'\n").encode()


class DownloadsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.server = downloads.serve(self.data, ROOT / 'www', {digest(DOWNLOAD)}, {digest(PUBLISH)}, b'k' * 32,
                                      ('127.0.0.1', 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, token=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        sent = {**({'Authorization': f'Bearer {token}'} if token else {}), **(headers or {})}
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    def publish(self, version, name='App-Setup-{}.exe', data=INSTALLER):
        name = name.format(version)
        self.assertEqual(201, self.call('PUT', f'/publish/{version}/{name}', data, PUBLISH)[0])
        self.assertEqual(201, self.call('PUT', f'/publish/{version}/latest.yml', feed(version, name, data), PUBLISH)[0])
        return name

    def promote(self, version, channel='stable'):
        return self.call('POST', f'/publish/{version}/promote', json.dumps({'channel': channel}), PUBLISH)

    def test_site_is_public_and_feed_needs_a_download_token(self):
        status, headers, body = self.call('GET', '/')
        self.assertEqual(200, status)
        self.assertIn(b'Reference desktop app', body)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(401, self.call('GET', '/updates/stable/latest.yml')[0])
        self.assertEqual(401, self.call('GET', '/updates/stable/latest.yml', token=PUBLISH)[0])
        self.assertEqual(404, self.call('GET', '/updates/stable/latest.yml', token=DOWNLOAD)[0])
        self.assertEqual(404, self.call('GET', '/../server.py')[0])

    def test_tokens_have_separate_scopes(self):
        self.assertEqual(401, self.call('PUT', '/publish/1.0.0/App.exe', b'x', DOWNLOAD)[0])
        self.assertEqual(401, self.call('POST', '/publish/1.0.0/promote', b'{"channel":"stable"}', DOWNLOAD)[0])
        with self.assertRaisesRegex(SystemExit, 'must differ'):
            downloads.serve(self.data, ROOT / 'www', {digest(DOWNLOAD)}, {digest(DOWNLOAD)}, b'k' * 32, ('127.0.0.1', 0))

    def test_promotion_serves_exact_bytes_and_ranges_electron_updater_uses(self):
        name = self.publish('1.0.0')
        self.assertEqual(200, self.promote('1.0.0')[0])
        status, headers, body = self.call('GET', '/updates/stable/latest.yml?noCache=1abc', token=DOWNLOAD)
        self.assertEqual((200, 'no-store'), (status, headers['Cache-Control']))
        self.assertIn(b'version: 1.0.0', body)
        status, headers, body = self.call('GET', f'/updates/stable/{name}', token=DOWNLOAD)
        self.assertEqual((200, INSTALLER), (status, body))
        self.assertEqual(('bytes', 'application/octet-stream'), (headers['Accept-Ranges'], headers['Content-Type']))
        self.assertIn('immutable', headers['Cache-Control'])
        status, headers, body = self.call('GET', f'/updates/stable/{name}', token=DOWNLOAD, headers={'Range': 'bytes=10-19'})
        self.assertEqual((206, INSTALLER[10:20], f'bytes 10-19/{len(INSTALLER)}'), (status, body, headers['Content-Range']))
        status, headers, body = self.call('GET', f'/updates/stable/{name}', token=DOWNLOAD, headers={'Range': 'bytes=-5'})
        self.assertEqual((206, INSTALLER[-5:]), (status, body))
        status, headers, body = self.call('GET', f'/updates/stable/{name}', token=DOWNLOAD,
                                          headers={'Range': 'bytes=0-3, 100-103'})
        self.assertEqual(206, status)
        boundary = headers['Content-Type'].split('boundary=')[1]
        self.assertEqual(int(headers['Content-Length']), len(body))
        parts = [part for part in body.split(f'--{boundary}'.encode()) if b'Content-Range' in part]
        self.assertEqual([INSTALLER[0:4], INSTALLER[100:104]], [part.split(b'\r\n\r\n', 1)[1][:-2] for part in parts])
        self.assertEqual(416, self.call('GET', f'/updates/stable/{name}', token=DOWNLOAD,
                                        headers={'Range': f'bytes={len(INSTALLER)}-'})[0])

    def test_promotion_refuses_missing_or_altered_files(self):
        self.call('PUT', '/publish/2.0.0/latest.yml', feed('2.0.0', 'App-Setup-2.0.0.exe', INSTALLER), PUBLISH)
        status, _, body = self.promote('2.0.0')
        self.assertEqual(409, status)
        self.assertIn(b'not uploaded', body)
        self.call('PUT', '/publish/2.0.0/App-Setup-2.0.0.exe', INSTALLER[:-1] + b'X', PUBLISH)
        status, _, body = self.promote('2.0.0')
        self.assertEqual(409, status)
        self.assertIn(b'sha512', body)
        self.assertIsNone(downloads.Store(self.data).channel('stable'))

    def test_files_are_immutable_and_names_are_bounded(self):
        self.publish('1.0.0')
        self.assertEqual(409, self.call('PUT', '/publish/1.0.0/App-Setup-1.0.0.exe', b'other', PUBLISH)[0])
        for path in ('/publish/1.0/App.exe', '/publish/1.0.0/..', '/publish/1.0.0/.hidden', '/publish/1.0.0/a%2Fb'):
            with self.subTest(path=path):
                self.assertIn(self.call('PUT', path, b'x', PUBLISH)[0], (400, 404))
        self.assertEqual([], list((self.data / 'releases' / '1.0.0').glob('.upload-*')))

    def test_channel_switch_and_rollback_to_a_release_it_served(self):
        self.publish('1.0.0')
        self.promote('1.0.0')
        self.publish('1.1.0', data=INSTALLER[::-1])
        self.assertEqual(409, self.call('POST', '/publish/rollback', json.dumps({'channel': 'stable', 'version': '1.1.0'}),
                                        PUBLISH)[0])
        status, _, body = self.promote('1.1.0')
        self.assertEqual((200, '1.0.0'), (status, json.loads(body)['previous']))
        self.assertIn(b'version: 1.1.0', self.call('GET', '/updates/stable/latest.yml', token=DOWNLOAD)[2])
        self.assertEqual(404, self.call('GET', '/updates/stable/App-Setup-1.0.0.exe', token=DOWNLOAD)[0])
        status, _, _ = self.call('POST', '/publish/rollback', json.dumps({'channel': 'stable', 'version': '1.0.0'}), PUBLISH)
        self.assertEqual(200, status)
        self.assertIn(b'version: 1.0.0', self.call('GET', '/updates/stable/latest.yml', token=DOWNLOAD)[2])
        self.assertEqual(INSTALLER, self.call('GET', '/updates/stable/App-Setup-1.0.0.exe', token=DOWNLOAD)[2])
        self.assertEqual(404, self.call('GET', '/updates/beta/latest.yml', token=DOWNLOAD)[0])

    def test_signed_browser_links_expire_and_cannot_be_forged(self):
        name = self.publish('1.0.0')
        self.assertEqual(401, self.call('POST', '/api/link', json.dumps({'version': '1.0.0', 'file': name}))[0])
        self.assertEqual(404, self.call('POST', '/api/link', json.dumps({'version': '1.0.0', 'file': 'latest.yml'}), DOWNLOAD)[0])
        status, _, body = self.call('POST', '/api/link', json.dumps({'version': '1.0.0', 'file': name}), DOWNLOAD)
        link = json.loads(body)['url']
        status, headers, body = self.call('GET', link)
        self.assertEqual((200, INSTALLER), (status, body))
        self.assertIn('attachment', headers['Content-Disposition'])
        self.assertEqual(403, self.call('GET', link.replace('1.0.0', '1.0.1', 1))[0])
        self.assertEqual(403, self.call('GET', link[:-1] + ('0' if link[-1] != '0' else '1'))[0])
        # A correctly signed link past its expiry is refused too.
        expired = str(int(time.time()) - 1)
        signed = downloads.hmac.new(b'k' * 32, f'1.0.0/{name}/{expired}'.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(403, self.call('GET', f'/d/1.0.0/{name}?expires={expired}&signature={signed}')[0])

    def test_feed_parser_reads_electron_builder_output(self):
        text = feed('3.2.1', 'App 3.2.1.dmg', b'data').decode() + "  - url: App-3.2.1-mac.zip\n    sha512: abc\n    size: 9\n"
        version, entries = downloads.feed_entries(text)
        self.assertEqual('3.2.1', version)
        self.assertEqual(['App 3.2.1.dmg', 'App-3.2.1-mac.zip'], [entry['url'] for entry in entries])
        self.assertEqual('9', entries[1]['size'])


if __name__ == '__main__':
    unittest.main()
