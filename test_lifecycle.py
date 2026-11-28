import base64
import hashlib
import hmac
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import lifecycle
import onboarding
import promotion
from control import ControlError
from test_package import reference
from testkit import OP, VIEW, harness


def packaged_policy(h, server):
    return {'root': str(h.root / server / 'projects'), 'registries': ['localhost:5000/'],
            'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'transfer-out', 'transfer-in', 'dns-check'],
            'caddy': {'container': 'caddy', 'sites': str(h.root / server / 'sites')}, 'archive_image': 'busybox@sha256:' + 'b' * 64}


def add_host(h, server, **fields):
    import fixtures
    if server not in fixtures.SERVERS:
        fields.setdefault('collector', lambda: fixtures.snapshot('arcsales-01', int(time.time())))
    instance = h.add_agent(server, environment='production', **fields)
    path = h.write_policy(server, {})
    data = json.loads(path.read_text())
    data['packages'] = packaged_policy(h, server)
    path.write_text(json.dumps(data))
    instance.telemetry()
    return instance


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        self.demo_host = add_host(self.h, 'vlyntro-core-01')
        self.h.request('template-register', manifest=json.dumps(reference()))
        self.customer = self.h.request('customer-create', company='Northwind Glass', email='dana@northwind.example', crm_ref='crm-1')

    def create(self, **fields):
        return self.h.request('demo-create', customer=self.customer, template='reference-crm', **fields)

    def test_template_versions_are_immutable_and_validated(self):
        with self.assertRaisesRegex(ControlError, 'already registered'):
            self.h.request('template-register', manifest=json.dumps(reference()))
        broken = reference()
        broken['images']['app'] = 'localhost:5000/reference-crm:latest'
        broken['version'] = '1.0.1'
        with self.assertRaisesRegex(ControlError, 'digest'):
            self.h.request('template-register', manifest=json.dumps(broken))
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('template-register', VIEW, manifest=json.dumps({**reference(), 'version': '2'}))

    def test_one_click_demo_seals_credentials_and_reveals_once_audited(self):
        demo = self.create(**{'branding.color': '#2A6F4E', 'module.pipeline': 'on'})
        self.assertEqual(demo['project'], 'demo-northwind-glass')
        self.assertEqual(demo['hostnames'], {'app': 'northwind-glass.demo.vlyntro.com'})
        job = self.h.job(demo['job'])
        login = self.h.request('reveal', instance=demo['instance'])
        self.assertGreaterEqual(len(login['password']), 24)
        with self.h.executor.store.connection() as db:
            for table in ('jobs', 'commands', 'reveals', 'journal'):
                dump = json.dumps([dict(row) for row in db.execute(f'SELECT * FROM {table}')])
                self.assertNotIn(login['password'], dump, f'plaintext password stored in {table}')
        self.assertEqual(job['args']['instance']['branding'], {'company': 'Northwind Glass', 'color': '#2A6F4E'})
        self.assertEqual(job['args']['instance']['modules'], ['pipeline'])
        self.assertEqual(self.h.request('customer', customer=self.customer)['customer']['stage'], 'demo')
        with self.assertRaisesRegex(ControlError, 'Operator'):
            self.h.request('reveal', VIEW, instance=demo['instance'])
        events = [row['event'] for row in self.h.executor.store.overview()['audit']]
        self.assertIn('revealed', events)
        with self.assertRaisesRegex(ControlError, 'already exists'):
            self.create()

    def test_dispatch_and_completion_activate_the_demo(self):
        demo = self.create()
        self.h.executor.run_job()
        with patch('instances.provision', return_value={'activation': 'active', 'detail': 'ok'}) as provision:
            self.demo_host.actions['provision'] = provision
            self.demo_host.poll()
        command = provision.call_args.args[1]
        self.assertEqual(command['args']['instance']['profile'], 'demo')
        password = self.h.request('reveal', instance=demo['instance'])['password']
        self.assertNotIn(password, json.dumps(command))
        view = self.h.request('customers', VIEW)
        self.assertEqual(view['customers'][0]['instances'][0]['status'], 'active')
        self.assertEqual(view['events'], [])

    def test_no_capable_host_and_expiry(self):
        with self.assertRaisesRegex(ControlError, 'must be online'):
            self.h.request('demo-create', customer=self.customer, template='reference-crm', slug='x', server='nowhere')
        demo = self.create(days='1')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE instances SET status='active', expires_at=1 WHERE id=?", (demo['instance'],))
            db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (demo['job'],))
        lifecycle.expiry_tick(self.h.executor)
        with self.h.executor.store.connection() as db:
            job = db.execute("SELECT * FROM jobs WHERE action='suspend'").fetchone()
        self.assertEqual((job['actor'], job['project'], job['detail']), ('system:expiry', 'demo-northwind-glass', 'Demo expired'))
        with self.assertRaisesRegex(ControlError, 'Extend the demo'):
            with self.h.executor.store.connection(write=True) as db:
                db.execute("UPDATE instances SET status='suspended' WHERE id=?", (demo['instance'],))
            self.h.request('demo-resume', instance=demo['instance'])
        self.h.request('demo-extend', instance=demo['instance'], days='7')


class CrmEventTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        self.h.executor.crm_secret = 'k' * 64
        self.customer = self.h.request('customer-create', company='Northwind', email='dana@northwind.example', crm_ref='crm-1')

    def send(self, kind, event_id=None, stamp=None, secret=None, customer=None):
        body = json.dumps({'id': event_id or 'evt_' + 'a' * 10, 'type': kind, 'customer': customer or {'ref': 'crm-1'}}).encode()
        stamp = str(stamp or int(time.time()))
        signature = hmac.new((secret or 'k' * 64).encode(), stamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
        return self.h.executor.agent_request({'type': 'external:crm-event', 'raw': base64.b64encode(body).decode(),
                                              'signature': f't={stamp},v1={signature}'})

    def stage(self):
        return self.h.request('customer', customer=self.customer)['customer']['stage']

    def test_signed_events_advance_once_and_never_backwards(self):
        self.assertEqual(self.send('proposal.accepted', 'evt_accepted1')['status'], 'applied')
        self.assertEqual(self.stage(), 'won')
        self.assertEqual(self.send('proposal.accepted', 'evt_accepted1'), {'duplicate': True})
        self.assertEqual(self.send('proposal.sent', 'evt_sentlate1')['status'], 'ignored')
        self.assertEqual(self.stage(), 'won')
        self.assertEqual(self.send('invoice.paid', 'evt_paid00001', customer={'email': 'DANA@northwind.example'})['status'], 'applied')
        self.assertEqual(self.stage(), 'paid')
        self.assertEqual(self.send('invoice.paid', 'evt_unknown01', customer={'ref': 'other'})['status'], 'unmatched')
        for kwargs in ({'secret': 'x' * 64, 'event_id': 'evt_forged001'}, {'stamp': int(time.time()) - 900, 'event_id': 'evt_stale0001'}):
            with self.subTest(kwargs), self.assertRaisesRegex(ControlError, 'Rejected'):
                self.send('customer.lost', **kwargs)
        with self.assertRaisesRegex(ControlError, 'Unknown executor request'):
            self.h.request('external:crm-event', raw='', signature='')


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.h = harness(self)
        self.demo_host = add_host(self.h, 'vlyntro-core-01')
        self.vps = add_host(self.h, 'northwind-vps')
        self.h.request('server-update', host='northwind-vps', address='203.0.113.7')
        self.h.request('template-register', manifest=json.dumps(reference()))
        self.customer = self.h.request('customer-create', company='Northwind Glass', email='dana@northwind.example')
        demo = self.h.request('demo-create', customer=self.customer, template='reference-crm')
        self.instance = demo['instance']
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE instances SET status='active' WHERE id=?", (self.instance,))
            db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (demo['job'],))

    def plan(self, **fields):
        return self.h.request('promotion-start', instance=self.instance, server='northwind-vps', **fields)

    def test_readiness_requires_a_closed_sale_or_recorded_override(self):
        with self.assertRaisesRegex(ControlError, 'won or paid'):
            self.plan()
        plan = self.plan(override='Verbal approval from the owner; PO pending')
        view = self.h.request('promotion', plan=plan)
        self.assertIn('Override recorded', view['stages'][0]['evidence']['warnings'][0])
        self.assertEqual([item['status'] for item in view['stages'] if item['key'] in promotion.SELECTIVE_ONLY], ['skipped'] * 4)
        with self.assertRaisesRegex(ControlError, 'already in progress'):
            self.plan(override='again')

    def test_clean_promotion_dispatches_provision_without_demo_data_and_gates_go_live(self):
        with self.h.executor.store.connection(write=True) as db:
            lifecycle.advance(db, self.h.executor, self.customer, 'paid', 'crm:invoice.paid', 'paid')
        plan = self.plan(owner_email='owner@northwind.example')
        self.h.request('promotion-select', plan=plan)
        promotion.pump(self.h.executor)
        view = self.h.request('promotion', plan=plan)
        self.assertEqual(view['current'], 'provision')
        job = self.h.job(view['stages'][4]['job'])
        self.assertEqual((job['server'], job['project'], job['action']), ('northwind-vps', 'crm-northwind-glass', 'provision'))
        self.assertEqual(job['args']['instance']['activation'], 'staged')
        self.assertFalse(job['args']['sample_data'])
        self.assertEqual(job['args']['instance']['hostnames'], {})
        with self.assertRaisesRegex(ControlError, 'not waiting for an approval'):
            self.h.request('promotion-approve', plan=plan, confirmation='GO LIVE crm-northwind-glass@northwind-vps')
        with self.h.executor.store.connection(write=True) as db:
            fresh = promotion.load(db, plan)
            for key in ('provision', 'verify'):
                promotion.mark(fresh, key, 'done')
            promotion.save(db, fresh)
            db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job['id'],))
        with self.assertRaisesRegex(ControlError, 'hostname'):
            self.h.request('promotion-domain', plan=plan)
        with self.assertRaisesRegex(ControlError, 'not reported'):
            self.h.request('promotion-domain', plan=plan, **{'host.app': 'crm.northwind.example'})
        with self.h.executor.store.connection(write=True) as db:  # The destination's next report includes the instance.
            reported = json.loads(db.execute("SELECT policy FROM telemetry WHERE server='northwind-vps'").fetchone()[0])
            reported['crm-northwind-glass'] = {'environment': 'production', 'actions': ['route', 'dns-check', 'go-live', 'suspend'],
                                               'services': ['web'], 'logs': True, 'budget': '', 'singletons': []}
            db.execute("UPDATE telemetry SET policy=? WHERE server='northwind-vps'", (json.dumps(reported),))
        with self.assertRaisesRegex(ControlError, 'public IP|hostname'):
            self.h.request('promotion-domain', plan=plan)
        self.h.request('promotion-domain', plan=plan, **{'host.app': 'crm.northwind.example'})
        dns = self.h.job(self.h.request('promotion', plan=plan)['stages'][8]['job'])
        self.assertEqual(dns['args'], {'hostnames': ['crm.northwind.example'], 'expected': ['203.0.113.7']})
        with self.h.executor.store.connection(write=True) as db:
            promotion.observe(db, {'id': dns['id']}, 'succeeded', {'dns': {'crm.northwind.example': {'ready': False}}, 'ready': False})
        self.assertEqual(self.h.request('promotion', plan=plan)['stages'][8]['status'], 'waiting')
        with self.h.executor.store.connection(write=True) as db:
            fresh = promotion.load(db, plan)
            promotion.mark(fresh, 'domain', 'done')
            promotion.save(db, fresh)
        with self.assertRaisesRegex(ControlError, 'Type GO LIVE'):
            self.h.request('promotion-approve', plan=plan, confirmation='go live')
        with self.assertRaisesRegex(ControlError, 'Type ROLLBACK'):
            self.h.request('promotion-rollback', plan=plan, confirmation='rollback')
        with self.assertRaisesRegex(ControlError, 'Wait for the running work'):
            self.h.request('promotion-rollback', plan=plan, confirmation='ROLLBACK crm-northwind-glass')
        with self.h.executor.store.connection(write=True) as db:
            db.execute("UPDATE jobs SET status='succeeded' WHERE status IN ('queued','running','dispatched')")
        self.h.request('promotion-rollback', plan=plan, confirmation=' ROLLBACK crm-northwind-glass ')
        self.assertEqual(self.h.request('promotion', plan=plan)['status'], 'rolled back')


class OnboardingTests(unittest.TestCase):
    def test_keys_fingerprints_and_bundle(self):
        private, public = onboarding.keypair('northwind-vps')
        self.assertTrue(private.startswith('-----BEGIN OPENSSH PRIVATE KEY-----'))
        self.assertTrue(public.startswith('ssh-ed25519 ') and public.endswith(' vlyntro-deploy-bootstrap-northwind-vps'))
        if shutil.which('ssh-keygen'):
            with tempfile.NamedTemporaryFile('w', suffix='.pub') as stream:
                stream.write(public + '\n')
                stream.flush()
                expected = subprocess.run(['ssh-keygen', '-lf', stream.name], capture_output=True, text=True).stdout.split()[1]
            self.assertEqual(onboarding.fingerprint('203.0.113.7 ' + public.rsplit(' ', 1)[0]), expected)
        encoded, digest = onboarding.bundle()
        raw = base64.b64decode(encoded)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
        self.assertEqual(onboarding.bundle()[1], digest)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            self.assertEqual(sorted(archive.getnames()), sorted(onboarding.AGENT_FILES))

    def test_script_quotes_values_and_validates_inputs(self):
        settings = {'root': '/srv/vlyntro', 'registries': ['ghcr.io/kingnazz/'], 'archive_image': 'b@sha256:' + '0' * 64,
                    'caddy_image': 'c@sha256:' + '0' * 64, 'max_projects': 5, 'acme_email': 'ops@vlyntro.com'}
        text = onboarding.script('northwind-vps', "co'de$(id)", settings, 'aaaa', 'https://agents.vlyntro.com',
                                 ('accounts', 'agent'))
        self.assertIn("CODE='co'\"'\"'de$(id)'", text)
        self.assertEqual(subprocess.run(['bash', '-n'], input=text, text=True).returncode, 0)
        policy = json.loads(text.split("POLICY='", 1)[1].split("'\n", 1)[0])
        self.assertEqual(policy['packages']['prefixes'], ['demo-', 'crm-', 'dev-', 'site-', 'app-'])
        self.assertFalse(policy['projects'])
        self.assertIn('ports: ["80:80", "443:443", "443:443/udp"]', text)
        isolated = onboarding.script('northwind-vps', 'c', {**settings, 'publish': 'none'}, 'f', 'https://a.example', ('agent',))
        self.assertNotIn('ports:', isolated)
        for server, steps in (('bad;id', ('agent',)), ('ok', ('agent', 'rm -rf'))):
            with self.subTest(server), self.assertRaisesRegex(ControlError, 'Invalid'):
                onboarding.script(server, 'c', settings, 'f', 'https://a.example', steps)

    def test_flow_requires_pinned_host_key_before_bootstrap(self):
        h = harness(self)
        with self.assertRaisesRegex(ControlError, 'Publish'):
            h.request('onboard-settings', publish='0.0.0.0:80')
        h.request('register', host='northwind-vps', label='Northwind', environment='production', address='203.0.113.7')
        started = h.request('onboard-begin', server='northwind-vps')
        with self.assertRaisesRegex(ControlError, 'host key'):
            h.request('review', server='controller', project='northwind-vps', action='bootstrap')
        line = '203.0.113.7 ' + started['public_key'].rsplit(' ', 1)[0]
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, line + '\n', '')):
            scanned = h.request('onboard-scan', server='northwind-vps')
        with self.assertRaisesRegex(ControlError, 'scanned fingerprints'):
            h.request('onboard-trust', server='northwind-vps', fingerprint='SHA256:' + 'A' * 43)
        h.request('onboard-trust', server='northwind-vps', fingerprint=scanned['fingerprints'][0])
        draft = h.request('review', server='controller', project='northwind-vps', action='bootstrap')
        self.assertEqual(draft['phrase'], 'BOOTSTRAP northwind-vps@controller')
        with h.executor.store.connection() as db:
            stored = db.execute('SELECT private_key FROM onboarding').fetchone()[0]
        self.assertNotIn('PRIVATE KEY', stored)
        with self.assertRaisesRegex(ControlError, 'Images must be pinned'):
            h.request('onboard-settings', caddy_image='caddy:latest')
        self.assertNotIn('public_key', h.request('onboarding', VIEW)['onboarding'][0])


class BootstrapHardeningTests(unittest.TestCase):
    """Review finding: an interrupted bootstrap must not orphan an authorized key, and SSH hardening must be verified."""

    SETTINGS = {'root': '/srv/vlyntro', 'registries': ['ghcr.io/kingnazz/'], 'archive_image': 'b@sha256:' + '0' * 64,
                'caddy_image': 'c@sha256:' + '0' * 64, 'max_projects': 5, 'acme_email': 'ops@vlyntro.com'}

    def test_the_key_is_removed_before_any_step_and_only_reported_once_gone(self):
        text = onboarding.script('northwind-vps', 'c', self.SETTINGS, 'f', 'https://a.example')
        self.assertLess(text.index('\nremove_key\n'), text.index('step packages'), 'removal must come before every step')
        with tempfile.TemporaryDirectory() as folder:
            keys = Path(folder) / 'authorized_keys'
            keys.write_text('ssh-ed25519 AAAA operator@laptop\nssh-ed25519 BBBB vlyntro-deploy-bootstrap-northwind-vps\n')
            snippet = onboarding.REMOVE_KEY.replace('/root/.ssh/authorized_keys', str(keys))
            for _ in range(2):  # Idempotent: a cleanup run after a removal still confirms.
                ran = subprocess.run(['bash', '-c', 'set -euo pipefail\nMARKER=vlyntro-deploy-bootstrap-northwind-vps\n' + snippet],
                                     capture_output=True, text=True)
                self.assertEqual((ran.returncode, ran.stdout.strip()), (0, 'VLYNTRO-KEY-REMOVED'), ran.stderr)
            self.assertEqual(keys.read_text(), 'ssh-ed25519 AAAA operator@laptop\n', 'other keys are kept')
            keys.write_text('ssh-ed25519 BBBB vlyntro-deploy-bootstrap-northwind-vps\n')
            Path(folder).chmod(0o500)  # The key cannot be removed here, so nothing may claim it was.
            try:
                ran = subprocess.run(['bash', '-c', 'set -euo pipefail\nMARKER=vlyntro-deploy-bootstrap-northwind-vps\n' + snippet],
                                     capture_output=True, text=True)
                if os.geteuid() != 0:  # Root ignores directory permissions; the Mac worker runs unprivileged.
                    self.assertNotIn('VLYNTRO-KEY-REMOVED', ran.stdout)
            finally:
                Path(folder).chmod(0o700)

    def test_hardening_wins_over_provider_drop_ins_and_is_verified_as_applied(self):
        text = onboarding.script('northwind-vps', 'c', self.SETTINGS, 'f', 'https://a.example', ('ssh',))
        self.assertIn('/etc/ssh/sshd_config.d/00-vlyntro.conf', text)  # Sorts before 50-cloud-init.conf.
        self.assertIn('rm -f /etc/ssh/sshd_config.d/60-vlyntro.conf', text)
        self.assertIn('-T -C', text)
        for setting in ('passwordauthentication no', 'kbdinteractiveauthentication', 'permitrootlogin (prohibit-password'):
            self.assertIn(setting, text)
        self.assertLess(text.index('-T -C'), text.index('VLYNTRO-SSH-VERIFIED'))
        self.assertEqual(subprocess.run(['bash', '-n'], input=text, text=True).returncode, 0)

    def ready(self):
        h = harness(self)
        h.request('register', host='northwind-vps', label='Northwind', environment='production', address='203.0.113.7')
        started = h.request('onboard-begin', server='northwind-vps')
        line = '203.0.113.7 ' + started['public_key'].rsplit(' ', 1)[0]
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, line + '\n', '')):
            scanned = h.request('onboard-scan', server='northwind-vps')
        h.request('onboard-trust', server='northwind-vps', fingerprint=scanned['fingerprints'][0])
        return h

    def run_controller_job(self, h, action, session):
        draft = h.confirm('controller', 'northwind-vps', action)
        with patch('onboarding.ssh_session', return_value=session) as ssh:
            h.executor.run_job()
        return h.job(draft['id']), ssh

    def stored(self, h):
        with h.executor.store.connection() as db:
            return dict(db.execute('SELECT status, private_key FROM onboarding').fetchone())

    def test_an_interrupted_bootstrap_keeps_the_key_until_the_server_confirms_removal(self):
        h = self.ready()
        job, _ = self.run_controller_job(h, 'bootstrap', ('', 'Connection reset by peer', False))
        self.assertEqual(job['status'], 'failed')
        self.assertIn('may still be authorized', job['detail'])
        self.assertEqual(self.stored(h)['status'], 'cleanup required')
        self.assertTrue(self.stored(h)['private_key'], 'the only copy that can remove the key must not be destroyed')
        with self.assertRaisesRegex(ControlError, 'Remove it first'):
            h.request('onboard-begin', server='northwind-vps')  # A new key would overwrite the one still authorized.
        with self.assertRaisesRegex(ControlError, 'host key'):
            h.request('review', server='controller', project='northwind-vps', action='bootstrap')
        job, ssh = self.run_controller_job(h, 'bootstrap-cleanup', ('', 'Connection timed out', False))
        self.assertEqual((job['status'], self.stored(h)['status']), ('failed', 'cleanup required'))
        self.assertIn('VLYNTRO-KEY-REMOVED', ssh.call_args.args[3], 'the cleanup session only removes the key')
        self.assertNotIn('step packages', ssh.call_args.args[3])
        job, _ = self.run_controller_job(h, 'bootstrap-cleanup', ('VLYNTRO-KEY-REMOVED\n', '', True))
        self.assertEqual(job['status'], 'succeeded')
        self.assertEqual(self.stored(h), {'status': 'bootstrap failed', 'private_key': ''})
        h.request('onboard-begin', server='northwind-vps')  # Retrying is possible again with a fresh key.

    def test_console_removal_must_be_confirmed_with_the_phrase(self):
        h = self.ready()
        self.run_controller_job(h, 'bootstrap', ('VLYNTRO-STEP packages\n', 'Connection reset', False))
        with self.assertRaisesRegex(ControlError, 'Type KEY REMOVED northwind-vps'):
            h.request('onboard-discard', server='northwind-vps', confirmation='yes')
        h.request('onboard-discard', server='northwind-vps', confirmation='KEY REMOVED northwind-vps')
        self.assertEqual(self.stored(h), {'status': 'bootstrap failed', 'private_key': ''})

    def test_a_timeout_after_removal_destroys_the_key_and_unverified_hardening_fails(self):
        h = self.ready()
        job, _ = self.run_controller_job(h, 'bootstrap', ('VLYNTRO-KEY-REMOVED\nVLYNTRO-STEP packages\n',
                                                          'The SSH session did not finish within 30 minutes', False))
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(self.stored(h), {'status': 'bootstrap failed', 'private_key': ''})
        h = self.ready()
        finished = 'VLYNTRO-KEY-REMOVED\nVLYNTRO-STEP ssh\nVLYNTRO-BOOTSTRAP-OK\n'  # Hardening ran but was never confirmed.
        job, _ = self.run_controller_job(h, 'bootstrap', (finished, '', True))
        self.assertEqual(job['status'], 'failed')
        self.assertIn('SSH hardening could not be verified', job['detail'])


if __name__ == '__main__':
    unittest.main()
