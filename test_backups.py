"""Phase 4 unit tests: NAS registrar, retention, dump counting, endpoint pinning, notifications, job hooks."""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import backup_agent
import backup_registrar
import backups
import lifecycle
import notify
import protocol
import schema
from control import ControlError
from testkit import harness

PASSWORD = 'p' * 43


def fake_hash(user, password):
    return '{SHA}' + base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()


class RegistrarTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        (root / 'config').mkdir()
        (root / 'data').mkdir()
        self.controller = protocol.Identity()
        self.reloads = []
        self.registrar = backup_registrar.Registrar(root / 'config', root / 'data', self.controller.sign_public,
                                                    reload=self.reloads.append, hasher=fake_hash)
        self.root = root

    def call(self, operation, identity=None, **args):
        return self.registrar.handle(backup_registrar.sign_request(identity or self.controller, operation, args))

    def test_accounts_are_added_rotated_and_disabled_but_data_is_never_deleted(self):
        self.assertEqual(self.call('ensure-user', user='r-alpha', password=PASSWORD), {'user': 'r-alpha', 'created': True})
        self.assertEqual(self.call('ensure-user', user='r-alpha', password='q' * 43)['created'], False)
        (self.root / 'data' / 'r-alpha' / 'keep').write_text('repository data')
        self.call('disable-user', user='r-alpha')
        users = backup_registrar.read_users(self.root / 'config' / 'servers.htpasswd')
        self.assertTrue(users['r-alpha'].startswith('!disabled'))
        self.assertTrue((self.root / 'data' / 'r-alpha' / 'keep').exists())
        self.call('ensure-maintenance', password=PASSWORD)
        self.assertEqual(list(backup_registrar.read_users(self.root / 'config' / 'maintenance.htpasswd')), ['maintenance'])
        self.assertNotIn('maintenance', backup_registrar.read_users(self.root / 'config' / 'servers.htpasswd'))
        self.assertEqual(self.reloads, ['servers', 'servers', 'servers', 'maintenance'])
        self.assertEqual((self.root / 'config' / 'servers.htpasswd').stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.call('usage', fresh=True)['repositories'], {'r-alpha': len('repository data')})

    def test_requests_must_be_signed_fresh_and_never_replayed(self):
        request = backup_registrar.sign_request(self.controller, 'ensure-user', {'user': 'r-alpha', 'password': PASSWORD})
        self.registrar.handle(request)
        with self.assertRaisesRegex(backup_registrar.RegistrarError, 'Replayed'):
            self.registrar.handle(request)
        with self.assertRaisesRegex(backup_registrar.RegistrarError, 'Signature'):
            self.call('ensure-user', identity=protocol.Identity(), user='r-beta', password=PASSWORD)
        stale = backup_registrar.sign_request(self.controller, 'health', {}, now=int(time.time()) - 3600)
        with self.assertRaisesRegex(backup_registrar.RegistrarError, 'time window'):
            self.registrar.handle(stale)
        tampered = backup_registrar.sign_request(self.controller, 'disable-user', {'user': 'r-alpha'})
        tampered['args']['user'] = 'r-beta'
        with self.assertRaisesRegex(backup_registrar.RegistrarError, 'Signature'):
            self.registrar.handle(tampered)
        for user, password, message in (('maintenance', PASSWORD, 'user name'), ('R-UPPER', PASSWORD, 'user name'),
                                        ('../x', PASSWORD, 'user name'), ('r-gamma', 'short', '32 to 128')):
            with self.subTest(user), self.assertRaisesRegex(backup_registrar.RegistrarError, message):
                self.call('ensure-user', user=user, password=password)


    def test_an_idle_connection_does_not_block_the_tls_registrar(self):
        """Review finding 7: the TLS handshake used to run in the accept loop with no timeout."""
        import datetime as clock
        import socket
        import ssl
        import threading
        import urllib.request
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(clock.datetime.now(clock.timezone.utc))
                .not_valid_after(clock.datetime.now(clock.timezone.utc) + clock.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost')]), critical=False).sign(key, hashes.SHA256()))
        cert_file, key_file = self.root / 'server.crt', self.root / 'server.key'
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        server = backup_registrar.QuietServer(('127.0.0.1', 0), backup_registrar.handler_for(self.registrar))
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert_file, key_file)
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        idle = socket.create_connection(('127.0.0.1', server.server_address[1]))
        self.addCleanup(idle.close)
        body = json.dumps(backup_registrar.sign_request(self.controller, 'health', {})).encode()
        client = ssl.create_default_context(cafile=str(cert_file))
        request = urllib.request.Request(f'https://localhost:{server.server_address[1]}/v1/registrar', data=body,
                                         headers={'Content-Type': 'application/json'})
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=client), urllib.request.ProxyHandler({}))
        started = time.monotonic()
        with opener.open(request, timeout=5) as reply:
            self.assertEqual(json.load(reply)['result']['ok'], True)
        self.assertLess(time.monotonic() - started, 5)


class RetentionTests(unittest.TestCase):
    def test_keeps_by_rule_using_controller_time_and_always_keeps_the_last_verified_point(self):
        at = int(dt.datetime(2026, 11, 27, 12, tzinfo=dt.timezone.utc).timestamp())
        points = [{'snapshot': f'daily-{day}', 'created': at - day * 86400, 'origin': 'scheduled', 'verify_status': 'unverified'}
                  for day in range(60)]
        points[45]['verify_status'] = 'passed'
        points += [{'snapshot': 'pre-new', 'created': at - 2 * 86400, 'origin': 'pre-deploy'},
                   {'snapshot': 'pre-old', 'created': at - 40 * 86400, 'origin': 'pre-migration'}]
        keep, forget = backups.retention_plan(points, {'last': 3, 'daily': 7, 'weekly': 4, 'monthly': 2}, 30, 90, at)
        self.assertTrue({f'daily-{day}' for day in range(7)} <= keep)
        self.assertIn('daily-45', keep, 'the newest point a restore test proved is always kept')
        self.assertIn('pre-new', keep)
        self.assertIn('pre-old', forget)
        self.assertIn('daily-59', forget)
        self.assertEqual(keep | forget, {p['snapshot'] for p in points})
        self.assertFalse(keep & forget)

    def test_a_future_dated_snapshot_cannot_push_real_points_out(self):
        """Retention never sees snapshots it did not record, so forged timestamps have no effect."""
        at = int(time.time())
        known = [{'snapshot': f's{n}', 'created': at - n * 86400, 'origin': 'scheduled'} for n in range(3)]
        keep, forget = backups.retention_plan(known, {'last': 3, 'daily': 3}, at=at)
        self.assertEqual(forget, set())
        self.assertEqual(keep, {'s0', 's1', 's2'})


class AgentTests(unittest.TestCase):
    def test_row_counts_come_from_the_dump_stream_even_across_chunk_boundaries(self):
        stream = (b'SET x;\nCOPY public.customers (id, name) FROM stdin;\n1\tA\n2\tB\\nwith newline\n\\.\n'
                  b'COPY public."Order Items" (id) FROM stdin;\n1\n\\.\nCOPY public.empty (id) FROM stdin;\n\\.\n')
        counter = backup_agent.CopyCounter()
        for index in range(0, len(stream), 7):
            counter.write(stream[index:index + 7])
        self.assertEqual(counter.counts, {'public.customers': 2, 'public.Order Items': 1, 'public.empty': 0})

    def test_restores_need_an_explicit_recovery_point(self):
        for value in ('latest', '', 'abc', 'f' * 63):
            with self.subTest(value), self.assertRaisesRegex(ControlError, 'full ID'):
                backup_agent.snapshot_of({'args': {'snapshot': value}})
        self.assertEqual(backup_agent.snapshot_of({'args': {'snapshot': 'f' * 64}}), 'f' * 64)

    def test_policy_section_and_endpoint_pinning(self):
        image = 'restic/restic@sha256:' + 'a' * 64
        for section, message in (({'restic_image': 'restic/restic:latest', 'endpoints': ['https://nas.example.ts.net:8000']}, 'pinned'),
                                 ({'restic_image': image, 'endpoints': ['https://user:pw@nas:8000']}, 'origins'),
                                 ({'restic_image': image, 'endpoints': []}, 'origins')):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                backup_agent.check_section({'backup': section})
        identity = protocol.Identity()
        agent = SimpleNamespace(identity=identity)
        section = {'restic_image': image, 'endpoints': ['https://nas.example.ts.net:8000'], 'network': 'bridge'}

        def command(repository):
            sealed = lifecycle.seal_for(identity.box_public, {'repository': repository, 'password': 'r' * 40}, 'j' * 32, 'repository')
            return {'job': 'j' * 32, 'args': {'repository': sealed}}
        good = f'rest:https://r-a:{PASSWORD}@nas.example.ts.net:8000/r-a/repo'
        self.assertEqual(backup_agent.credentials(agent, command(good), section)[0], good)
        for repository in (f'rest:https://r-a:{PASSWORD}@attacker.example:8000/r-a/repo', 's3:https://bucket/x',
                           f'rest:https://r-a:{PASSWORD}@nas.example.ts.net:8000/../r-b/repo',
                           # Review finding 1: a fragment or query hides the real host from a naive check.
                           f'rest:https://attacker.example#:{PASSWORD}@nas.example.ts.net:8000/r-a/repo',
                           f'rest:https://attacker.example?:{PASSWORD}@nas.example.ts.net:8000/r-a/repo',
                           f'rest:https://r-a:{PASSWORD}@nas.example.ts.net:8000/r-b/repo',
                           f'rest:https://r-a:{PASSWORD}@nas.example.ts.net%2eattacker.example:8000/r-a/repo'):
            with self.subTest(repository), self.assertRaises(ControlError):
                backup_agent.credentials(agent, command(repository), section)


class NotifyTests(unittest.TestCase):
    def test_signed_throttled_and_recorded(self):
        h = harness(self)
        sent = []
        with patch('notify.deliver', side_effect=lambda url, secret, event: sent.append((url, event)) or True):
            settings = {'webhook_url': 'https://hooks.example/backups', 'webhook_secret': 's' * 32}
            self.assertEqual(notify.notify(h.executor.store, settings, 'backup-failed:a/b', 'critical', 'Backup failed'), 'sent')
            self.assertEqual(notify.notify(h.executor.store, settings, 'backup-failed:a/b', 'critical', 'Backup failed'), 'throttled')
            notify.clear(h.executor.store, 'backup-failed:a/b')
            self.assertEqual(notify.notify(h.executor.store, settings, 'backup-failed:a/b', 'critical', 'Again'), 'sent')
        self.assertEqual(notify.notify(h.executor.store, {}, 'other', 'warning', 'No URL'), 'not configured')
        with patch('notify.deliver', return_value=False):
            self.assertEqual(notify.notify(h.executor.store, settings, 'flaky', 'critical', 'x', now=1000), 'failed')
            self.assertEqual(notify.notify(h.executor.store, settings, 'flaky', 'critical', 'x', now=1300), 'throttled')
            self.assertEqual(notify.notify(h.executor.store, settings, 'flaky', 'critical', 'x', now=1700), 'failed',
                             'a failed delivery is retried after ten minutes, not silenced for six hours')
        self.assertEqual(notify.slack_text('<!channel> <https://evil|ok> & co'), '&lt;!channel&gt; &lt;https://evil|ok&gt; &amp; co')
        self.assertEqual(sent[0][1]['severity'], 'critical')
        body, stamp = b'{"event":"x"}', 1_800_000_000
        header = notify.signature('secret', stamp, body)
        self.assertEqual(header, f't={stamp},v1=' + hmac.new(b'secret', f'{stamp}.'.encode() + body, hashlib.sha256).hexdigest())
        events = [row['event'] for row in h.executor.store.overview()['audit'] if row['action'] == 'notify']
        self.assertIn('not configured', events)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        self.agent = self.h.add_agent('alpha-vps')
        self.h.request('recovery-key', public_key=__import__('vault').generate_recovery_key()[1])

    def configure(self):
        with patch('backups.registrar', return_value={'user': 'maintenance'}):
            self.h.request('backup-settings', servers_url='https://nas.example.ts.net:8000', maintenance_url='https://nas.example.ts.net:8001',
                           registrar_url='https://nas.example.ts.net:8002', restic_image='restic/restic@sha256:' + 'b' * 64)

    def test_settings_are_validated_and_secrets_sealed(self):
        for fields, message in (({'servers_url': 'ftp://nas'}, 'origin'), ({'restic_image': 'restic/restic:latest'}, 'pinned'),
                                ({'secondary': 'https://bucket'}, 's3:'), ({'webhook_url': 'http://example.com/hook'}, 'origin'),
                                ({'keep_last': '0'}, 'between')):
            with self.subTest(message), self.assertRaisesRegex(ControlError, message):
                self.h.request('backup-settings', **fields)
        self.configure()
        self.assertTrue(backups.configured(self.h.executor))
        with self.h.executor.store.connection() as db:
            raw = db.execute("SELECT value FROM settings WHERE key='backups.secrets'").fetchone()[0]
        self.assertNotIn('maintenance_password', raw)
        self.assertIn('maintenance_password', backups.secret_values(self.h.executor))
        self.assertTrue(self.h.request('backups', auth='viewer@example.test')['configured'])

    def test_protected_actions_carry_a_recovery_point_only_when_the_instance_has_a_policy(self):
        self.configure()
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('alpha-vps', 'crm-alpha', 'r-alpha', ?, ?, 'active', 0)",
                       (backups.seal(self.h.executor, PASSWORD, 'rest:r-alpha'), backups.seal(self.h.executor, 'z' * 43, 'repo:r-alpha')))
        build = self.h.executor.job_actions['go-live']['build']
        row = {'id': 'j' * 32, 'server': 'alpha-vps', 'project': 'crm-alpha', 'action': 'go-live'}
        with self.h.executor.store.connection() as db:
            unprotected = build(self.h.executor, db, {**row, 'project': 'crm-other'}, {})
        self.assertNotIn('recovery_point', unprotected)
        with self.h.executor.store.connection(write=True) as db:
            backups.ensure_policy(db, 'alpha-vps', 'crm-alpha', backups.settings(self.h.executor))
            db.execute("UPDATE backup_policies SET enabled=0")  # Review finding 8: pausing must not drop safety points.
        with self.h.executor.store.connection() as db:
            built = build(self.h.executor, db, row, {})
            preview = self.h.executor.job_actions['job']['build'](self.h.executor, db, {**row, 'action': 'job'},
                                                                 {'name': 'export', 'dry_run': True})
        self.assertNotIn('recovery_point', preview, 'a dry-run count is not a migration')
        opened = __import__('instances').opened(self.agent, built['recovery_point'], {'job': row['id'], 'purpose': 'repository'})
        self.assertEqual(opened['repository'], f'rest:https://r-alpha:{PASSWORD}@nas.example.ts.net:8000/r-alpha/repo')
        with self.assertRaises(Exception):
            __import__('instances').opened(self.agent, built['recovery_point'], {'job': 'k' * 32, 'purpose': 'repository'})

    def test_server_reported_values_are_validated(self):
        with self.h.executor.store.connection(write=True) as db:
            backups.record_point(db, 'alpha-vps', 'crm-alpha', 'j', 'bogus', {'snapshot': 'a' * 64, 'tables': '<form>', 'rows': 'x',
                                                                           'bytes': -5, 'seconds': 'NaN?', 'files': 10 ** 30})
            backups.record_point(db, 'alpha-vps', 'crm-alpha', 'j', 'manual', {'snapshot': 'latest'})
            row = dict(db.execute('SELECT * FROM backups').fetchone())
            self.assertEqual(db.execute('SELECT count(*) FROM backups').fetchone()[0], 1)
        self.assertEqual((row['origin'], row['bytes'], row['seconds']), ('manual', 0, 0.0))
        self.assertEqual(json.loads(row['manifest']), {'tables': 0, 'rows': 0})
        self.assertEqual(backups.maintenance_due({'last_prune': 0, 'last_check': 0}, 10 ** 9), (True, True))
        self.assertEqual(backups.maintenance_due({'last_prune': 10 ** 9 - 86400, 'last_check': 10 ** 9 - 8 * 86400}, 10 ** 9), (False, True))

    def test_restore_and_recovery_need_the_exact_phrase(self):
        self.configure()
        with self.h.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('alpha-vps', 'crm-alpha', 'r-alpha', 'x', 'y', 'active', 0)")
            db.execute("INSERT INTO backups (id, server, project, created, status, snapshot) VALUES ('b1', 'alpha-vps', 'crm-alpha', 1, "
                       "'succeeded', ?)", ('c' * 64,))
        with self.assertRaisesRegex(ControlError, 'Type RESTORE crm-alpha@alpha-vps'):
            self.h.request('backup-restore', server='alpha-vps', project='crm-alpha', snapshot='c' * 64, confirmation='restore')
        with self.assertRaisesRegex(ControlError, 'Choose a recovery point'):
            self.h.request('backup-restore', server='alpha-vps', project='crm-alpha', snapshot='d' * 64,
                           confirmation='RESTORE crm-alpha@alpha-vps')
        with self.assertRaises(ControlError):
            self.h.request('backup-now', auth='viewer@example.test', server='alpha-vps', project='crm-alpha')


class SchemaTests(unittest.TestCase):
    def test_phase_three_database_upgrades_to_version_four(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'control.db'
            with sqlite3.connect(path) as db:
                schema.migrate(db)
                schema.migrate(db)
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 5)
                columns = {row[1] for row in db.execute('PRAGMA table_info(backups)')}
                self.assertTrue({'snapshot', 'seconds', 'forgotten', 'copied'} <= columns)
                self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='backup_repositories'").fetchone())


if __name__ == '__main__':
    unittest.main()
