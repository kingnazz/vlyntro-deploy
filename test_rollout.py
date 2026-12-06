"""Regression coverage for rollout image checks and the isolated legacy rehearsal."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import executor
from ops.rollout.legacy_rehearsal import rehearse

ROOT = Path(__file__).resolve().parent
REVISION = 'b' * 40
IMAGE_ID = 'sha256:' + 'a' * 64
LOCAL = f'vlyntro-phase5-deploy@{IMAGE_ID}'
REGISTRY = 'ghcr.io/kingnazz/vlyntro-deploy@sha256:' + 'c' * 64


class RolloutImageTests(unittest.TestCase):
    def check(self, purpose, ref, row):
        return subprocess.run(['bash', '-c', '''
source ops/rollout/common.sh
inspect_result=$4
docker() { printf '%s\n' "$inspect_result"; }
check_image "$1" "$2" "$3"
''', 'test', purpose, ref, REVISION, row], cwd=ROOT, text=True, capture_output=True)

    def metadata(self, ref, image_id=IMAGE_ID, platform='linux/amd64', revision=REVISION):
        return f'{image_id}|{platform}|{revision}|{ref}'

    def network(self, value, inspect='bridge false'):
        env = {'PATH': '/usr/bin:/bin'} | ({'STAGE_RESTORE_NETWORK': value} if value is not None else {})
        return subprocess.run(['bash', '-c', '''
source ops/rollout/common.sh
docker() { [[ $1 == network ]] || exit 9; [[ -n $INSPECT ]] && printf '%s\n' "$INSPECT"; }
restore_network
'''], cwd=ROOT, text=True, capture_output=True, env=env | {'INSPECT': inspect})

    def test_restore_network_defaults_to_bridge_and_accepts_a_named_bridge(self):
        self.assertEqual(self.network(None).stdout.strip(), 'bridge')
        self.assertEqual(self.network('vlyntro-backup-egress').stdout.strip(), 'vlyntro-backup-egress')

    def test_restore_network_refuses_host_none_internal_missing_or_malformed(self):
        for value, inspect in (('host', 'host false'), ('none', 'null false'), ('lab', 'bridge true'), ('gone', ''),
                               ('bad name', 'bridge false'), ('-x', 'bridge false')):
            with self.subTest(value=value):
                result = self.network(value, inspect)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('STAGE_RESTORE_NETWORK', result.stderr)

    def test_local_config_digest_is_accepted_only_for_rollback(self):
        result = self.check('rollback', LOCAL, self.metadata(LOCAL))
        self.assertEqual((result.returncode, result.stdout.strip()), (0, IMAGE_ID))
        self.assertNotEqual(self.check('candidate', LOCAL, self.metadata(LOCAL)).returncode, 0)

    def test_registered_local_digest_must_still_equal_the_image_id(self):
        result = self.check('rollback', LOCAL, self.metadata(LOCAL, image_id='sha256:' + 'd' * 64))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('content-addressed image ID', result.stderr)

    def test_wrong_platform_revision_or_unregistered_reference_refused(self):
        for row in (self.metadata(REGISTRY, platform='linux/arm64'),
                    self.metadata(REGISTRY, revision='d' * 40), self.metadata(LOCAL)):
            with self.subTest(row=row):
                self.assertNotEqual(self.check('candidate', REGISTRY, row).returncode, 0)
        self.assertEqual(self.check('candidate', REGISTRY, self.metadata(REGISTRY)).returncode, 0)

    def test_production_compose_orders_overlays_and_targets_both_gateways(self):
        command = '''
source ops/rollout/common.sh
docker() { printf '%s\n' "$@"; }
production_compose "$production_dir/compose.fleet.yaml" "$production_env" \
  up -d --no-deps --no-build --pull never "${production_services[@]}"
'''
        args = subprocess.check_output(['bash', '-c', command], cwd=ROOT, text=True).splitlines()
        self.assertEqual([args[i+1] for i, flag in enumerate(args) if flag == '-f'], [
            f'/opt/vlyntro-deploy-phase5/{name}' for name in (
                'compose.fleet.yaml', 'compose.seattle.yaml', 'compose.prod-agent.yaml', 'compose.prod-dashboard.yaml')])
        self.assertEqual(args[-4:], ['dashboard', 'controller', 'gateway', 'gateway-production'])
        self.assertIn('--no-deps', args)


class LegacyRehearsalTests(unittest.TestCase):
    def test_opens_copied_state_and_refuses_anonymous_requests_without_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            store = executor.Store(state / 'control.db')
            identity = executor.controller_identity(state / 'controller-identity.json')
            with store.connection(write=True) as db:
                store.record(db, {'id': 'staging', 'actor': 'test', 'action': 'verify'}, 'prepared')
            socket_path = state / 'probe.sock'
            with patch.object(executor.Executor, 'work', side_effect=AssertionError('worker invoked')), \
                 patch.object(executor, 'AgentRequestHandler', side_effect=AssertionError('agent listener started')), \
                 redirect_stdout(StringIO()) as trace:
                rehearse(state, socket_path)
            self.assertIn('PASS rollback_controller_started', trace.getvalue())
            self.assertIn('PASS rollback_anonymous_refused', trace.getvalue())
            self.assertFalse(socket_path.exists())
            self.assertEqual(executor.controller_identity(state / 'controller-identity.json').sign_public, identity.sign_public)

    def test_rejects_a_blank_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with self.assertRaisesRegex(RuntimeError, 'restored database and controller identity'):
                rehearse(state, state / 'probe.sock')
