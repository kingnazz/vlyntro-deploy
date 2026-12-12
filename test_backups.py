"""Phase 4 unit tests: NAS registrar, retention, dump counting, endpoint pinning, notifications, job hooks."""
import base64
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import re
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
import instances
import recovery
import runtime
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


class LockWaitTests(unittest.TestCase):
    """A backup that meets the weekly prune or check waits for the lock instead of failing at once."""

    def test_controller_restic_waits_for_another_clients_lock(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=b'{}', stderr=b'')
        with patch('backups.restic_binary', lambda: '/usr/local/bin/restic'), patch('backups.subprocess.run', run):
            backups.restic('rest:https://nas/repo', 'secret', ['prune', '--max-unused', '10%'])
        self.assertEqual(calls[0][:4], ['/usr/local/bin/restic', '--no-cache', '--retry-lock', '10m'])
        self.assertEqual(calls[0][4:], ['prune', '--max-unused', '10%'])
        self.assertNotIn('secret', ' '.join(calls[0]))

    def test_agent_restic_waits_for_another_clients_lock(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=b'{}')
        section = {'network': 'vlyntro-backup', 'restic_image': 'restic/restic@sha256:' + 'b' * 64}
        with tempfile.TemporaryDirectory() as root, patch('backup_agent.subprocess.run', run):
            backup_agent.restic(section, Path(root), ['backup', '/backup'])
        command = calls[0]
        image = command.index(section['restic_image'])
        self.assertEqual(command[image + 1:], ['--repository-file', '/run/vlyntro/repository', '--password-file',
                                               '/run/vlyntro/password', '--no-cache', '--retry-lock', '10m', 'backup', '/backup'])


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


class OverdueTests(unittest.TestCase):
    """A job stuck in 'needs review' holds the project's slot; the scheduler must say so instead of going quiet."""
    HOOK = {'webhook_url': 'https://hooks.example/backups', 'webhook_secret': 's' * 32}

    def setUp(self):
        self.h = harness(self)
        self.executor = self.h.executor
        self.at = int(time.time())

    def seed(self, created_ago, last_success_ago=0, last_run_ago=None, stuck=True, points=False):
        with self.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('alpha-vps', 'crm-alpha', 'r-alpha', 'x', 'y', 'active', ?)", (self.at - created_ago,))
            backups.ensure_policy(db, 'alpha-vps', 'crm-alpha', backups.settings(self.executor), every=86400)
            db.execute('UPDATE backup_policies SET last_success=?, last_run=?, last_verify=0',
                       (self.at - last_success_ago if last_success_ago else 0,
                        self.at - (last_run_ago if last_run_ago is not None else 2 * 86400)))
            if points:
                db.execute("INSERT INTO backups (id, server, project, created, status, snapshot) VALUES ('b1', 'alpha-vps', "
                           "'crm-alpha', ?, 'succeeded', ?)", (self.at - 100, 'c' * 64))
            if stuck:
                db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server) VALUES "
                           "('stuck', 'op', 'crm-alpha', 'stop', 'needs review', 1, 1, '', 'alpha-vps')")

    def tick(self):
        sent = []
        with patch('backups.configured', return_value=True), patch('backups.refresh_usage'), \
                patch('backups.notification_settings', return_value=self.HOOK), \
                patch('notify.deliver', side_effect=lambda url, secret, event: sent.append(event) or True):
            backups.tick(self.executor)
        return [event['key'] for event in sent]

    def test_due_backup_that_cannot_be_queued_still_alerts_once_overdue(self):
        self.seed(created_ago=30 * 86400, last_success_ago=3 * 86400)
        self.assertEqual(self.tick(), ['overdue:alpha-vps/crm-alpha'])
        self.assertEqual(self.tick(), [], 'throttled: no alert on every tick')

    def test_not_yet_overdue_policy_stays_quiet(self):
        self.seed(created_ago=30 * 86400, last_success_ago=86400 + 7200)
        self.assertEqual(self.tick(), [])

    def test_never_succeeded_policy_alerts_after_two_intervals_and_an_hour(self):
        self.seed(created_ago=2 * 86400 + 3600 - 60)
        self.assertEqual(self.tick(), [])
        with self.executor.store.connection(write=True) as db:
            db.execute('UPDATE backup_repositories SET created=?', (self.at - 2 * 86400 - 3700,))
        self.assertEqual(self.tick(), ['overdue:alpha-vps/crm-alpha'])

    def test_success_clears_the_alert_so_the_next_lapse_is_reported(self):
        self.seed(created_ago=30 * 86400, last_success_ago=3 * 86400)
        self.assertEqual(self.tick(), ['overdue:alpha-vps/crm-alpha'])
        job = {'id': 'ok', 'server': 'alpha-vps', 'project': 'crm-alpha'}
        with self.executor.store.connection(write=True) as db:
            backups.backup_finished(db, job, 'succeeded', {'snapshot': 'd' * 64})
        backups.drain(self.executor)
        with self.executor.store.connection(write=True) as db:
            db.execute('UPDATE backup_policies SET last_success=?, last_verify=?', (self.at - 3 * 86400, self.at))
        self.assertEqual(self.tick(), ['overdue:alpha-vps/crm-alpha'])

    def test_restore_test_that_cannot_be_queued_is_reported(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, points=True)
        self.verified_ago(7 * 86400 + backups.RESTORE_TEST_GRACE + 60)
        self.assertEqual(self.tick(), ['restore-test-blocked:alpha-vps/crm-alpha'])
        self.assertEqual(self.tick(), [])

    def verified_ago(self, seconds):
        with self.executor.store.connection(write=True) as db:
            db.execute('UPDATE backup_policies SET last_verify=?', (self.at - seconds,))

    def test_scheduler_own_queued_restore_test_is_not_reported_as_blocked(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, stuck=False, points=True)
        self.verified_ago(7 * 86400 + 60)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), [], 'the restore test queued on the first tick still holds the slot')

    def test_short_lived_job_holding_the_slot_is_not_reported(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, stuck=False, points=True)
        self.verified_ago(7 * 86400 + 60)
        with self.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server) VALUES "
                       "('deploy', 'op', 'crm-alpha', 'deploy', 'running', 1, 1, '', 'alpha-vps')")
        self.assertEqual(self.tick(), [])

    def test_job_in_needs_review_past_the_grace_is_reported(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, points=True)
        self.verified_ago(7 * 86400 + backups.RESTORE_TEST_GRACE - 60)
        self.assertEqual(self.tick(), [])
        self.verified_ago(7 * 86400 + backups.RESTORE_TEST_GRACE + 60)
        self.assertEqual(self.tick(), ['restore-test-blocked:alpha-vps/crm-alpha'])

    def test_blocked_warning_is_cleared_when_the_restore_test_is_queued_again(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, points=True)
        self.verified_ago(7 * 86400 + backups.RESTORE_TEST_GRACE + 60)
        self.assertEqual(self.tick(), ['restore-test-blocked:alpha-vps/crm-alpha'])
        with self.executor.store.connection(write=True) as db:
            db.execute("DELETE FROM jobs WHERE id='stuck'")
        self.assertEqual(self.tick(), [])  # queued: the throttle for the key is cleared
        with self.executor.store.connection(write=True) as db:
            db.execute("DELETE FROM jobs WHERE action='restore-test'")
            db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server) VALUES "
                       "('stuck', 'op', 'crm-alpha', 'stop', 'needs review', 1, 1, '', 'alpha-vps')")
        self.assertEqual(self.tick(), ['restore-test-blocked:alpha-vps/crm-alpha'], 'reported again at once, not throttled')

    def test_never_verified_policy_with_its_own_queued_restore_test_is_not_reported(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, stuck=False, points=True)  # last_verify = 0
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(), [], 'the restore test queued on the first tick still holds the slot')

    def test_never_verified_policy_with_a_short_deploy_in_the_slot_is_not_reported(self):
        self.seed(created_ago=86400, last_success_ago=100, last_run_ago=100, stuck=False, points=True)
        with self.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO jobs (id, actor, project, action, status, created, updated, detail, server) VALUES "
                       "('deploy', 'op', 'crm-alpha', 'deploy', 'running', 1, 1, '', 'alpha-vps')")
        self.assertEqual(self.tick(), [])

    def test_never_verified_policy_is_reported_once_its_first_test_is_long_overdue(self):
        self.seed(created_ago=30 * 86400, last_success_ago=100, last_run_ago=100, points=True)
        with self.executor.store.connection(write=True) as db:
            db.execute('UPDATE backups SET created=?', (self.at - 7 * 86400 - backups.RESTORE_TEST_GRACE - 60,))
        self.assertEqual(self.tick(), ['restore-test-blocked:alpha-vps/crm-alpha'])

    def test_unreadable_notification_secret_does_not_stop_the_tick(self):
        """A real failure: the sealed webhook secret is damaged, so alert() raises (VaultError), not ControlError."""
        self.seed(created_ago=30 * 86400, last_success_ago=3 * 86400)
        self.seed_second_policy()
        backups.save_secret_values(self.executor, {'webhook_secret': 's' * 32})
        with self.executor.store.connection(write=True) as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (backups.SECRETS,)).fetchone()
            blob = bytearray(base64.b64decode(json.loads(row[0])))
            blob[-5] ^= 0xFF
            db.execute('UPDATE settings SET value=? WHERE key=?',
                       (json.dumps(base64.b64encode(bytes(blob)).decode()), backups.SECRETS))
        out = io.StringIO()
        with patch('backups.configured', return_value=True), patch('backups.refresh_usage') as usage, \
                patch('sys.stdout', out):
            backups.tick(self.executor)
        usage.assert_called_once()
        self.assertIn('alert overdue:alpha-vps/crm-alpha (critical) not sent: VaultError', out.getvalue())
        self.assertIn('alert overdue:beta-vps/crm-beta (critical) not sent', out.getvalue(), 'the second policy was still processed')

    def test_non_base64_notification_secret_does_not_stop_the_tick(self):
        self.seed(created_ago=30 * 86400, last_success_ago=3 * 86400)
        with self.executor.store.connection(write=True) as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (backups.SECRETS, json.dumps('not base64 !!')))
        out = io.StringIO()
        with patch('backups.configured', return_value=True), patch('backups.refresh_usage') as usage, patch('sys.stdout', out):
            backups.tick(self.executor)
        usage.assert_called_once()
        self.assertIn('not sent: Error', out.getvalue())

    def seed_second_policy(self):
        with self.executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('beta-vps', 'crm-beta', 'r-beta', 'x', 'y', 'active', ?)", (self.at - 30 * 86400,))
            backups.ensure_policy(db, 'beta-vps', 'crm-beta', backups.settings(self.executor), every=86400)
            db.execute("UPDATE backup_policies SET last_success=?, last_run=?, last_verify=0 WHERE project='crm-beta'",
                       (self.at - 3 * 86400, self.at - 100))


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


class RecoveryFenceTests(unittest.TestCase):
    """Review finding: the old server must be fenced before the NAS password is rotated, and stay fenced."""

    def setUp(self):
        self.h = harness(self)
        self.source = self.h.add_agent('alpha-vps')  # Online: it keeps collecting commands throughout.
        self.target = self.h.add_agent('beta-vps')
        with patch('backups.registrar', return_value={'user': 'maintenance'}):
            self.h.request('backup-settings', servers_url='https://nas.example.ts.net:8000',
                           maintenance_url='https://nas.example.ts.net:8001', registrar_url='https://nas.example.ts.net:8002',
                           restic_image='restic/restic@sha256:' + 'b' * 64)
        executor = self.h.executor
        with executor.store.connection(write=True) as db:
            db.execute("INSERT INTO backup_repositories (server, project, user, rest_secret, password_secret, status, created) "
                       "VALUES ('alpha-vps', 'crm-alpha', 'r-alpha', ?, ?, 'active', 0)",
                       (backups.seal(executor, PASSWORD, 'rest:r-alpha'), backups.seal(executor, 'z' * 43, 'repo:r-alpha')))
            backups.ensure_policy(db, 'alpha-vps', 'crm-alpha', backups.settings(executor), every=3600)
            db.execute("INSERT INTO backups (id, server, project, created, status, snapshot) "
                       "VALUES ('b1', 'alpha-vps', 'crm-alpha', 1, 'succeeded', ?)", ('c' * 64,))
            db.execute("INSERT INTO instances VALUES ('i-alpha', 'cust', 'alpha-vps', 'crm-alpha', 'production', 'reference-crm', "
                       "'1.0.0', 'active', '{}', '{}', 0, 1, 1, 'j', '')")
        patcher = patch.object(executor, 'permitted', lambda *args, **kwargs: None)  # Agent policy is not under test.
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, value in (('lifecycle.template', {'name': 'reference-crm', 'version': '1.0.0'}),
                              ('package.check_instance', {'profile': 'production', 'project': 'crm-alpha'})):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(executor.fleet, 'capabilities', return_value={'packages': True, 'backup': True})
        patcher.start()
        self.addCleanup(patcher.stop)

    def recover(self, target='beta-vps'):
        return self.h.request('backup-recover', instance='i-alpha', target=target, confirmation=f'RECOVER crm-alpha@{target}')

    def source_commands(self):
        return [c for c in self.h.executor.fleet.deliver('alpha-vps') if c['project'] == 'crm-alpha']

    def test_the_online_source_is_fenced_before_rotation_and_never_receives_the_new_password(self):
        executor = self.h.executor
        # A backup was already handed to the source but not collected yet.
        queued = backups.enqueue(executor, 'alpha-vps', 'crm-alpha', 'backup-offsite', {'kind': 'scheduled'}, 'Scheduled')
        executor.run_job()
        self.assertEqual(self.h.job(queued)['status'], 'dispatched')
        seen = {}

        def registrar(_, operation, **args):
            # The moment the password changes, the source must already be cut off.
            with executor.store.connection() as db:
                seen['fence'] = backups.fenced(db, 'alpha-vps', 'crm-alpha')
                seen['issuable'] = backups._repository(db, 'alpha-vps', 'crm-alpha')
                seen['pending'] = db.execute("SELECT count(*) FROM commands WHERE server='alpha-vps' AND status='pending'").fetchone()[0]
            seen['password'] = args['password']
            return {'user': args['user']}

        with patch('backups.registrar', side_effect=registrar):
            started = self.recover()
        self.assertEqual(seen['fence'], 'beta-vps')
        self.assertIsNone(seen['issuable'], 'no credentials may be built for the old mapping once rotation starts')
        self.assertEqual(seen['pending'], 0, 'commands the source had not collected are withdrawn')
        self.assertEqual(self.source_commands(), [])
        # Whatever the scheduler or an operator asks later, nothing is built or sent to the source for this project.
        executor.tick()
        later = backups.enqueue(executor, 'alpha-vps', 'crm-alpha', 'backup-offsite', {'kind': 'manual'}, 'Manual')
        while executor.run_job():
            pass
        self.assertEqual(self.h.job(later)['status'], 'failed')
        self.assertIn('fenced', self.h.job(later)['detail'])
        self.assertEqual(self.h.job(queued)['status'], 'failed', 'the withdrawn backup is reported, not left dispatched')
        self.assertEqual(self.source_commands(), [])
        # The rotated password reaches only the replacement, sealed to it.
        with executor.store.connection() as db:
            provision = json.loads(db.execute('SELECT args FROM jobs WHERE id=?', (started['job'],)).fetchone()[0])
        opened = __import__('instances').opened(self.target, provision['restore'], {'job': started['job'], 'purpose': 'repository'})
        self.assertIn(seen['password'], opened['repository'])
        with self.assertRaises(Exception):
            __import__('instances').opened(self.source, provision['restore'], {'job': started['job'], 'purpose': 'repository'})
        # The hand-over reactivates the repository on the new server only; the source stays fenced.
        backups.adopt_job(executor, {'args': json.dumps({'server': 'beta-vps', 'project': 'crm-alpha', 'previous': 'alpha-vps'}),
                                     'actor': 'system:backup'})
        with executor.store.connection() as db:
            self.assertIsNotNone(backups._repository(db, 'beta-vps', 'crm-alpha'))
            self.assertEqual(backups.fenced(db, 'alpha-vps', 'crm-alpha'), 'beta-vps')

    def test_a_restored_production_instance_stays_staged_until_it_goes_live(self):
        completions = self.h.executor.fleet.completions
        job = {'server': 'alpha-vps', 'project': 'crm-alpha'}

        def status():
            with self.h.executor.store.connection() as db:
                return db.execute("SELECT status FROM instances WHERE id='i-alpha'").fetchone()[0]
        with self.h.executor.store.connection(write=True) as db:
            completions['restore-offsite'](db, job, 'succeeded', {'activation': 'staged', 'outbound': 'disabled'})
        self.assertEqual(status(), 'staged')
        with self.h.executor.store.connection(write=True) as db:
            completions['go-live'](db, job, 'succeeded', {'outbound': 'live'})
        self.assertEqual(status(), 'active')

    def test_an_interrupted_recovery_resumes_onto_the_same_target_only(self):
        with patch('backups.registrar', side_effect=ControlError('NAS unreachable')), self.assertRaises(ControlError):
            self.recover()
        with self.h.executor.store.connection() as db:
            self.assertEqual(backups.fenced(db, 'alpha-vps', 'crm-alpha'), 'beta-vps', 'the fence survives the failure')
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE action='provision'").fetchone()[0], 0)
        self.h.add_agent('gamma-vps')
        with self.assertRaisesRegex(ControlError, 'resume it onto beta-vps'):
            self.recover('gamma-vps')
        with patch('backups.registrar', return_value={'user': 'r-alpha'}):
            self.recover()
        with self.h.executor.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE action='provision'").fetchone()[0], 1)
        self.assertEqual(self.source_commands(), [])


class FakeHost:
    """The parts of a server a restore touches: PostgreSQL databases, Docker volumes and the application's state."""

    MANIFEST = {'database': {'name': 'crm', 'user': 'crm'}, 'volumes': {'documents': {'class': 'customer'}},
                'services': {'web': {}, 'worker': {'singleton': True}}}
    INSTANCE = {'profile': 'production', 'project': 'crm-x', 'activation': 'active', 'outbound': 'live'}

    def __init__(self, test, fail=()):
        self.databases = {'crm': {'public.customers': 25}}
        self.oids = {'crm': 16384}  # A database's identity: renames keep it.
        self.volumes = {'crm-x_documents': 'contract v2'}
        self.running, self.rendered, self.fail, self.suppressed = True, [], set(fail), True
        self.events = []
        module = backup_agent
        for name, value in {
                'restore_database': self.restore_database, 'restore_volumes': self.restore_volumes,
                'table_counts': self.counts,
                'psql': self.psql, 'volume_digest': lambda packages, name: self.volumes[name], 'copy_volume': self.copy,
                'outbound_suppressed': lambda packages, project, manifest: self.suppressed and not self.running_singletons(),
                'settings': lambda agent: {'restic_image': 'r@sha256:' + 'a' * 64},
                'credentials': lambda agent, command, section: ('rest:https://u:p@nas/u/repo', 'pw'),
                'ensure_image': lambda image: None}.items():
            patcher = patch.object(module, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        for target, value in (('recovery.read_rendered', self.read_rendered),
                              ('instances.load', lambda packages, project: (Path('/nonexistent'), self.MANIFEST, dict(self.INSTANCE), {})),
                              ('instances.compose', self.compose), ('instances.render_files', self.render),
                              ('instances.start', self.start), ('instances.remember', lambda *args: None),
                              ('instances.fingerprint', lambda *args: 'f'), ('runtime.mutate', self.mutate),
                              ('package.check_instance', lambda manifest, instance: instance),
                              ('runtime.docker', self.docker), ('backup_agent.subprocess.run', self.remove)):
            patcher = patch(target, value)
            patcher.start()
            test.addCleanup(patcher.stop)

    def running_singletons(self):
        return self.running and self.rendered and self.rendered[-1] == 'active'

    def step(self, name):
        self.events.append(name)
        if name in self.fail:
            self.fail.discard(name)  # Fails once, like a real fault; the rollback's own steps then work.
            raise ControlError(f'simulated failure: {name}')

    def counts(self, packages, project, database, name):
        self.events.append(f'counts {name}')
        return dict(self.databases[name])

    def restore_database(self, section, packages, project, manifest, root, snapshot, name=None):
        self.step('stage database')
        self.databases[name] = {'public.customers': 30}
        self.oids[name] = max(self.oids.values()) + 1
        return self.databases[name]

    def restore_volumes(self, section, project, manifest, root, snapshot, names=None):
        self.step('stage volumes')
        for name in names.values():
            self.volumes[name] = 'contract v1'

    def psql(self, packages, project, database, sql, name='postgres', timeout=300):
        renames = re.findall(r'ALTER DATABASE "([^"]+)" RENAME TO "([^"]+)"', sql)
        if sql.startswith("SELECT datname || '|' || oid FROM pg_database"):
            if 'list databases after swap' in self.fail and any(event.startswith('swap database') for event in self.events):
                raise ControlError('simulated failure: list databases')
            self.step('list databases')
            return '\n'.join(f'{name}|{oid}' for name, oid in self.oids.items())
        if sql.startswith('SELECT oid FROM pg_database'):
            name = re.search(r"datname = '([^']+)'", sql).group(1)
            self.step(f'identity {name}')
            return str(self.oids.get(name, ''))
        if sql.startswith('SELECT datname FROM pg_database WHERE datname IN ('):
            self.step('list databases')
            asked = re.findall(r"'([^']+)'", sql.split('IN (', 1)[1])
            return '\n'.join(name for name in asked if name in self.databases)
        if renames:
            label = 'swap database' if 'restore' in renames[1][0] or not any('failed' in b for _, b in renames) else 'swap back'
            # "<label> committed": the server commits, then the client fails (a dropped exec session, a timeout).
            committed_then_lost = f'{label} committed' in self.fail
            if label == 'swap back' and 'impostor' in self.fail:
                # Someone replaced the previous copy with another database of the same name before the rename back.
                self.oids[renames[1][0]] = max(self.oids.values()) + 1
            if not committed_then_lost:
                self.step(label)
            assert not self.running, 'databases are only renamed while the application is stopped'
            staged, oids = dict(self.databases), dict(self.oids)
            for old, new in renames:  # One transaction: all or nothing.
                staged[new] = staged.pop(old)
                oids[new] = oids.pop(old)
            self.databases, self.oids = staged, oids
            for dropped in re.findall(r'DROP DATABASE IF EXISTS "([^"]+)"', sql):
                self.databases.pop(dropped, None)
                self.oids.pop(dropped, None)
            if committed_then_lost:
                self.step(f'{label} committed')
            return ''
        for dropped in re.findall(r'DROP DATABASE IF EXISTS "([^"]+)"', sql):
            self.databases.pop(dropped, None)
            self.oids.pop(dropped, None)
        if 'SELECT datname FROM pg_database' in sql:
            keep = re.search(r"datname <> '([^']+)'", sql).group(1)
            return '\n'.join(name for name in self.databases if name.startswith('crm_pre_') and name != keep)
        return ''

    def copy(self, packages, source, target):
        if f'copy {source} -> {target} (lost)' in self.fail:  # It happens, then the response is lost.
            self.fail.discard(f'copy {source} -> {target} (lost)')
            self.volumes[target] = self.volumes[source]
            raise ControlError(f'simulated lost response: copy {source} -> {target}')
        self.step(f'copy {source} -> {target}')
        assert not self.running, 'live volumes are only replaced while the application is stopped'
        self.volumes[target] = self.volumes[source]
        if f'corrupt {target}' in self.fail and '-pre-' in source:
            self.volumes[target] += ' (tampered)'  # The copy back "succeeds" but the bytes are wrong.

    def compose(self, packages, project, *args, **options):
        self.step(args[0])
        if args[0] == 'stop':
            self.running = False

    def render(self, agent, packages, project, manifest, instance, generated, supplied=None):
        self.rendered.append(instance['activation'])
        self.config = dict(instance)

    def read_rendered(self, section, project):
        config = getattr(self, 'config', self.INSTANCE)
        return {'activation': config.get('activation', 'active'), 'outbound': config.get('outbound', 'disabled'), 'env': ''}

    def start(self, packages, project, manifest, wait=180):
        self.running = True  # A failing start may still have started some services: it is a partial start.
        self.step('start')

    def mutate(self, *args, timeout):
        if args[:2] == ('volume', 'create'):
            self.volumes.setdefault(args[-1], '')

    def docker(self, *args, **options):
        if args[:1] == ('ps',) and any('com.docker.compose.service=' in str(arg) for arg in args):
            return b'c0ffee' if self.running else b''
        if args[:2] == ('ps', '--all'):
            state = 'running' if self.running else 'exited'
            return '\n'.join(f'{name}\t{state}' for name in self.MANIFEST['services']).encode()
        if args[:2] == ('volume', 'ls'):
            return ' '.join(name for name in self.volumes if '-restore-' in name or '-pre-' in name).encode()
        return b''

    def remove(self, argv, **options):
        if argv[-3:-1] == ['rm', '--force']:
            self.volumes.pop(argv[-1], None)
        return SimpleNamespace(returncode=0)


class StagedRestoreTests(unittest.TestCase):
    """Review finding: an in-place restore must never leave the instance down with a partial restore."""

    COMMAND = {'project': 'crm-x', 'job': 'abcdef12' + '0' * 24,
               'args': {'snapshot': 'c' * 64, 'recovery_point': 'sealed', 'repository': 'sealed'}}

    def restore(self, host, **changes):
        command = {**self.COMMAND, 'args': {**self.COMMAND['args'], **changes}}
        root = Path(tempfile.mkdtemp())
        (root / 'crm-x').mkdir()
        self.section = {'root': str(root), 'archive_image': 'b@sha256:' + '0' * 64}
        agent = SimpleNamespace(policy=lambda: {'packages': self.section}, work_dir=root / 'work')
        agent.work_dir.mkdir()
        self.addCleanup(__import__('shutil').rmtree, root, True)
        return backup_agent.restore_action(agent, command, {})

    def test_a_verified_restore_swaps_and_comes_back_staged_with_outbound_off(self):
        host = FakeHost(self)
        host.databases['crm_pre_0ld0ld00'] = {'public.customers': 1}  # From an earlier restore.
        host.volumes['crm-x_documents-pre-0ld0ld00'] = 'contract v0'
        result = self.restore(host)
        self.assertNotIn('crm_pre_0ld0ld00', host.databases, 'only the latest restore keeps a previous copy')
        self.assertNotIn('crm-x_documents-pre-0ld0ld00', host.volumes)
        self.assertEqual(host.databases['crm'], {'public.customers': 30})
        self.assertEqual(host.databases['crm_pre_abcdef12'], {'public.customers': 25}, 'the previous data is kept')
        self.assertEqual(host.volumes['crm-x_documents'], 'contract v1')
        self.assertEqual(host.volumes['crm-x_documents-pre-abcdef12'], 'contract v2')
        self.assertNotIn('crm-x_documents-restore-abcdef12', host.volumes, 'staged copies are removed')
        self.assertEqual((result['activation'], result['outbound']), ('staged', 'disabled'))
        self.assertEqual(host.rendered, ['staged'])
        self.assertLess(host.events.index('stage database'), host.events.index('stop'), 'staging happens while the app still runs')

    def test_a_restore_without_a_pre_restore_point_is_refused(self):
        host = FakeHost(self)
        with self.assertRaisesRegex(ControlError, 'pre-restore recovery point'):
            self.restore(host, recovery_point=None)
        self.assertEqual(host.events, [])

    def test_an_incomplete_recovery_point_changes_nothing_live(self):
        for failing in ('stage database', 'stage volumes'):
            with self.subTest(failing):
                host = FakeHost(self, fail={failing})
                with self.assertRaisesRegex(ControlError, 'simulated'):
                    self.restore(host)
                self.assertTrue(host.running, 'the application never stopped')
                self.assertNotIn('stop', host.events)
                self.assertEqual((host.databases, host.volumes), ({'crm': {'public.customers': 25}}, {'crm-x_documents': 'contract v2'}))

    def test_a_failed_swap_is_rolled_back_and_checked(self):
        for failing in ('copy crm-x_documents-restore-abcdef12 -> crm-x_documents', 'start'):
            with self.subTest(failing):
                host = FakeHost(self, fail={failing})
                with self.assertRaisesRegex(ControlError, 'rolled back; the data is as it was before'):
                    self.restore(host)
                self.assertEqual(host.databases['crm'], {'public.customers': 25})
                self.assertEqual(host.volumes['crm-x_documents'], 'contract v2')
                self.assertEqual(host.rendered[-1], 'active', 'the original activation is restored')
                self.assertTrue(host.running)
                self.assertFalse([name for name in host.volumes if 'abcdef12' in name], 'no staging or aside copies are left')
                self.assertFalse([name for name in host.databases if 'abcdef12' in name or 'failed' in name])

    def test_a_swap_that_committed_before_psql_failed_is_rolled_back_and_proved(self):
        """Release blocker: psql failing after the server committed the rename must not be read as 'not committed'."""
        host = FakeHost(self, fail={'swap database committed'})
        with self.assertRaisesRegex(ControlError, 'rolled back; the data is as it was before'):
            self.restore(host)
        self.assertIn('swap back', host.events, 'the committed swap is renamed back')
        self.assertEqual(host.databases['crm'], {'public.customers': 25}, 'the live database is the original again')
        self.assertFalse([name for name in host.databases if name != 'crm'], 'no staging, previous or failed copy is left')
        self.assertEqual(host.rendered[-1], 'active')
        self.assertTrue(host.running)

    def test_a_swap_that_did_not_commit_is_rolled_back_without_renaming(self):
        host = FakeHost(self, fail={'swap database'})
        with self.assertRaisesRegex(ControlError, 'rolled back; the data is as it was before'):
            self.restore(host)
        self.assertNotIn('swap back', host.events)
        self.assertEqual(host.databases, {'crm': {'public.customers': 25}})
        self.assertTrue(host.running)

    def test_a_swap_whose_outcome_cannot_be_read_stops_for_review_and_keeps_every_copy(self):
        host = FakeHost(self, fail={'swap database committed', 'list databases after swap'})
        with self.assertRaisesRegex(runtime.OutcomeUnknown, 'may or may not have committed'):
            self.restore(host)
        self.assertFalse(host.running, 'the application stays stopped until someone looks')
        self.assertNotIn('swap back', host.events, 'nothing touches the databases')
        self.assertEqual(host.databases, {'crm': {'public.customers': 30}, 'crm_pre_abcdef12': {'public.customers': 25}},
                         'both copies are kept')
        self.assertEqual(host.volumes['crm-x_documents'], 'contract v2', 'the live volume was not replaced')

    def test_a_rollback_rename_that_committed_before_psql_failed_is_not_reported_as_unknown(self):
        host = FakeHost(self, fail={'start', 'swap back committed'})
        with self.assertRaisesRegex(ControlError, 'rolled back; the data is as it was before'):
            self.restore(host)
        self.assertEqual(host.databases['crm'], {'public.customers': 25})

    def test_a_rollback_rename_that_failed_ends_for_review(self):
        host = FakeHost(self, fail={'start', 'swap back'})
        with self.assertRaisesRegex(runtime.OutcomeUnknown, 'renaming the original database back did not happen'):
            self.restore(host)

    # Fail-closed rollback (Codex review): nothing starts unless the original data is proven back -------------

    SWAP_FAILS = 'copy crm-x_documents-restore-abcdef12 -> crm-x_documents'
    SWAP_COPIED_LOST = SWAP_FAILS + ' (lost)'  # The restored volume was copied in, and the response lost.

    def assert_blocked(self, host, message):
        with self.assertRaisesRegex(runtime.OutcomeUnknown, message):
            self.restore(host)
        self.assertNotIn('start', host.events, 'nothing may start when the rollback is not proven')
        self.assertFalse(host.running)
        self.assertEqual('staged', host.rendered[-1], 'the configuration left on disk keeps outbound delivery off')
        state = instances.recovery_state(self.section, 'crm-x')
        self.assertEqual('blocked', state['phase'])
        self.assertIn('baseline', state)
        return state

    def test_rename_back_aborted_keeps_both_databases_and_never_starts(self):
        host = FakeHost(self, fail={self.SWAP_FAILS, 'swap back'})
        self.assert_blocked(host, 'renaming the original database back did not happen')
        self.assertEqual({'public.customers': 30}, host.databases['crm'], 'the restored copy is still live, and stopped')
        self.assertEqual({'public.customers': 25}, host.databases['crm_pre_abcdef12'], 'the original is kept')
        self.assertIn('crm-x_documents-pre-abcdef12', host.volumes)
        self.assertIn('crm-x_documents-restore-abcdef12', host.volumes, 'recovery volumes are kept')

    def test_database_identity_mismatch_blocks_even_with_matching_names(self):
        host = FakeHost(self, fail={self.SWAP_FAILS, 'impostor'})
        self.assert_blocked(host, 'is not the original')
        self.assertTrue(any(name.startswith('crm_failed_') for name in host.databases), 'the restored copy is kept')

    def test_volume_rollback_failure_blocks(self):
        host = FakeHost(self, fail={self.SWAP_COPIED_LOST, 'copy crm-x_documents-pre-abcdef12 -> crm-x_documents'})
        self.assert_blocked(host, 'copying the documents volume back failed')
        self.assertEqual('contract v1', host.volumes['crm-x_documents'], 'the live volume is the restored one: it was not put back')
        self.assertEqual('contract v2', host.volumes['crm-x_documents-pre-abcdef12'], 'the original volume is kept')

    def test_volume_checksum_mismatch_blocks(self):
        host = FakeHost(self, fail={self.SWAP_COPIED_LOST, 'corrupt crm-x_documents'})
        self.assert_blocked(host, 'documents volume differs from before the restore')

    def test_partial_restart_is_stopped_verified_and_blocked(self):
        host = FakeHost(self, fail={self.SWAP_FAILS, 'start'})
        with self.assertRaisesRegex(runtime.OutcomeUnknown, 'restarting the application failed after the data was verified'):
            self.restore(host)
        started = host.events.index('start')
        for check in ('list databases', 'counts crm'):
            self.assertLess(max(i for i, event in enumerate(host.events) if event == check), started,
                            f'{check} must be verified before anything starts')
        self.assertEqual(['start'], [event for event in host.events if event == 'start'], 'started once, never retried')
        self.assertEqual('stop', host.events[-1], 'stopped again after the partial start')
        self.assertFalse(host.running)
        self.assertEqual('blocked', instances.recovery_state(self.section, 'crm-x')['phase'])

    def test_a_blocked_recovery_survives_a_restart_and_refuses_conflicting_actions(self):
        host = FakeHost(self, fail={self.SWAP_FAILS, 'swap back'})
        self.assert_blocked(host, 'did not happen')
        # Nothing in memory carries over: the file on disk is what an agent sees after a restart.
        for action in ('start', 'restart', 'resume', 'go-live', 'upgrade', 'configure', 'route', 'restore-offsite',
                       'backup-offsite', 'teardown', 'redeploy', 'job'):
            with self.subTest(action), self.assertRaisesRegex(runtime.OutcomeUnknown, 'blocked for recovery'):
                instances.guard_recovery(self.section, 'crm-x', action)
        for action in ('logs', 'restore-test', 'health-check', 'dns-check'):
            instances.guard_recovery(self.section, 'crm-x', action)
        marker = Path(self.section['root']) / 'crm-x' / 'recovery.json'
        for content in ('not json', '{}', '{"phase":null}'):
            with self.subTest(content):
                marker.write_text(content)
                with self.assertRaisesRegex(runtime.OutcomeUnknown, 'unreadable'):
                    instances.guard_recovery(self.section, 'crm-x', 'start')
                instances.guard_recovery(self.section, 'crm-x', 'logs')

    def test_a_verified_rollback_restarts_only_after_identity_counts_and_checksums(self):
        host = FakeHost(self, fail={self.SWAP_FAILS})
        with self.assertRaisesRegex(ControlError, 'rolled back; the data is as it was before'):
            self.restore(host)
        started = host.events.index('start')
        self.assertLess(host.events.index('swap back'), started)
        self.assertLess(max(i for i, event in enumerate(host.events) if event == 'list databases'), started)
        self.assertLess(max(i for i, event in enumerate(host.events) if event == 'counts crm'), started)
        self.assertIsNone(instances.recovery_state(self.section, 'crm-x'), 'a proven rollback clears the state')
        self.assertEqual('active', host.rendered[-1])

    def test_an_interrupted_restore_leaves_the_project_blocked(self):
        host = FakeHost(self)
        with patch.object(backup_agent, 'copy_volume', side_effect=KeyboardInterrupt):  # The agent dies mid-swap.
            with self.assertRaises(KeyboardInterrupt):
                self.restore(host)
        self.assertEqual('copying', instances.recovery_state(self.section, 'crm-x')['phase'], 'the persisted intent is left')
        with self.assertRaisesRegex(runtime.OutcomeUnknown, 'did not finish'):
            instances.guard_recovery(self.section, 'crm-x', 'start')

    def test_outbound_that_cannot_be_confirmed_off_is_rolled_back(self):
        host = FakeHost(self)
        host.suppressed = False
        with self.assertRaisesRegex(ControlError, 'Outbound delivery could not be confirmed off'):
            self.restore(host)
        self.assertEqual(host.databases['crm'], {'public.customers': 25})

    def test_a_rollback_that_cannot_be_proven_needs_review_and_keeps_the_previous_copy(self):
        host = FakeHost(self, fail={'start'})
        original = host.copy

        def corrupt(packages, source, target):
            original(packages, source, target)
            if source.endswith('-pre-abcdef12'):
                host.volumes[target] = 'half copied'

        host.copy = corrupt
        patch.object(backup_agent, 'copy_volume', corrupt).start()
        self.addCleanup(patch.stopall)
        with self.assertRaises(__import__('runtime').OutcomeUnknown):
            self.restore(host)
        self.assertEqual(host.volumes['crm-x_documents-pre-abcdef12'], 'contract v2', 'kept for the operator')


class SchemaTests(unittest.TestCase):
    def test_phase_three_database_upgrades_to_version_four(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'control.db'
            with sqlite3.connect(path) as db:
                schema.migrate(db)
                schema.migrate(db)
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 8)
                for table in ('provider_connections', 'provisions', 'server_profiles', 'customer_accounts', 'package_sources', 'dns_zones', 'deployments'):
                    self.assertTrue(db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone(), table)
                columns = {row[1] for row in db.execute('PRAGMA table_info(backups)')}
                self.assertTrue({'snapshot', 'seconds', 'forgotten', 'copied'} <= columns)
                self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='backup_repositories'").fetchone())


if __name__ == '__main__':
    unittest.main()


class UpgradeFailClosedTests(unittest.TestCase):
    """An update that fails after its migration started must not restart the previous version on that database."""

    def run_upgrade(self, migrate_fails=False, start_fails=False):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, root, True)
        (root / 'crm-x').mkdir()
        section = {'root': str(root), 'registries': ['localhost:5000/']}
        current = {'name': 'reference-crm', 'version': '1.0.0', 'database': {'name': 'crm'}, 'services': {'web': {}},
                   'branding': {}, 'modules': {}, 'public': {'roles': ['app']}}
        events = []

        def start(section, project, manifest, wait=180):
            events.append(('start', manifest['version']))
            if start_fails and manifest['version'] == '2.0.0':
                raise ControlError('the new version did not become healthy')
        patches = [patch('instances.load', return_value=(root / 'crm-x', current, {'profile': 'production', 'project': 'crm-x'}, {})),
                   patch('package.validate', side_effect=lambda manifest: manifest),
                   patch('package.digest', side_effect=lambda manifest: manifest['version']),
                   patch('package.check_instance', side_effect=lambda manifest, instance: instance),
                   patch('instances.ensure_images'), patch('instances.render_files'), patch('instances.compose'),
                   patch('instances.run_job', side_effect=lambda *a, **k: {'ok': not migrate_fails}),
                   patch('instances.start', side_effect=start), patch('instances.app_running', return_value=[]),
                   patch('recovery.stop_services'),
                   patch('recovery.observe_services', return_value={'running': [], 'stopped': ['web']}),
                   patch('instances.remember'), patch('instances.fingerprint')]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        agent = SimpleNamespace(policy=lambda: {'packages': section})
        command = {'project': 'crm-x', 'job': 'j' * 32, 'args': {'manifest': {**current, 'version': '2.0.0'}}}
        return section, events, lambda: instances.upgrade(agent, command, {})

    def test_failure_after_the_migration_blocks_instead_of_restarting_the_old_version(self):
        section, events, run = self.run_upgrade(migrate_fails=True)
        with self.assertRaisesRegex(runtime.OutcomeUnknown, 'after its migration started'):
            run()
        self.assertEqual([], events, 'neither version is started')
        self.assertEqual('blocked', instances.recovery_state(section, 'crm-x')['phase'])

    def test_unhealthy_new_version_after_migration_blocks(self):
        section, events, run = self.run_upgrade(start_fails=True)
        with self.assertRaises(runtime.OutcomeUnknown):
            run()
        self.assertEqual([('start', '2.0.0')], events, 'the previous version is never started on the migrated database')
        self.assertEqual('blocked', instances.recovery_state(section, 'crm-x')['phase'])
