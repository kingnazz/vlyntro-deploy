"""Checks for the unapplied Mac Studio app-release runner kit and the runner diagnosis script."""
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
KIT = ROOT / 'ops/mac-studio/app-release'


def pins():
    values = {}
    for line in (KIT / 'pins.env').read_text().splitlines():
        if line and not line.startswith('#'):
            key, _, value = line.partition('=')
            values[key] = value
    return values


class RunnerKitTests(unittest.TestCase):
    def test_pins_are_exact(self):
        values = pins()
        self.assertRegex(values['BUILDX_VERSION'], r'^v\d+\.\d+\.\d+$')
        for key in ('BUILDX_SHA256_ARM64', 'BUILDX_SHA256_AMD64'):
            self.assertRegex(values[key], r'^[0-9a-f]{64}$')
        self.assertRegex(values['QEMU_VERSION'], r'^\d+\.\d+\.\d+$')
        self.assertLessEqual(int(values['PROFILE_MEMORY_MIB']), 4096, 'the shared pool budget is 16 GiB')
        self.assertEqual(int(values['PROFILE_MEMORY_MIB']) % 512, 0, 'the scheduler verifies memory in 512 MiB steps')

    def test_release_workflow_uses_the_pinned_buildx(self):
        workflow = (ROOT / '.github/workflows/release.yml').read_text()
        self.assertIn(f"version: {pins()['BUILDX_VERSION']}", workflow)

    def test_scripts_parse_and_fail_closed(self):
        for name in ('buildx.sh', 'cleanup.sh', 'health.sh'):
            script = KIT / name
            subprocess.run(['bash', '-n', str(script)], check=True)
            self.assertRegex(script.read_text(), r'\nset -(eu|u)o pipefail\n', name)
        subprocess.run(['bash', '-n', str(ROOT / 'ops/mac-studio/diagnose.sh')], check=True)

    def test_buildx_check_matches_only_the_pinned_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            shutil.copy(KIT / 'buildx.sh', work / 'buildx.sh')
            plugin = work / 'docker-buildx'
            plugin.write_bytes(b'not the real plugin')
            plugin.chmod(0o755)
            digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
            text = (KIT / 'pins.env').read_text()
            for key in ('BUILDX_SHA256_ARM64', 'BUILDX_SHA256_AMD64'):
                text = re.sub(rf'^{key}=.*$', f'{key}={digest}', text, flags=re.M)
            (work / 'pins.env').write_text(text)
            env = {'BUILDX_TARGET': str(plugin), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}
            if not shutil.which('sha256sum', path=env['PATH']):
                self.skipTest('sha256sum is not available')
            ok = subprocess.run(['bash', str(work / 'buildx.sh'), 'check'], env=env, capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            plugin.write_bytes(b'tampered')
            bad = subprocess.run(['bash', str(work / 'buildx.sh'), 'check'], env=env, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('FAIL buildx', bad.stdout)

    def test_cleanup_never_runs_during_a_job_and_targets_the_runner_daemon(self):
        script = (KIT / 'cleanup.sh').read_text()
        self.assertIn("pgrep -f 'Runner.Worker'", script)
        self.assertIn('--keep-storage', script)
        self.assertNotIn('system prune', script)
        unit = (KIT / 'vlyntro-ci-cleanup.service').read_text()
        self.assertIn('User=vlyntro-deploy-runner', unit)
        self.assertIn('DOCKER_HOST=unix:///run/vlyntro-deploy-ci-docker/docker.sock', unit)
        self.assertIn('Persistent=true', (KIT / 'vlyntro-ci-cleanup.timer').read_text())
        for name in ('runner-limits.conf', 'docker-limits.conf'):
            self.assertRegex((KIT / name).read_text(), r'MemoryMax=\d+M')

    def test_diagnosis_uses_the_real_units_and_stays_read_only(self):
        script = (ROOT / 'ops/mac-studio/diagnose.sh').read_text()
        self.assertNotIn('actions.runner', script)
        self.assertIn('vlyntro-deploy-actions-runner.service', script)
        self.assertIn('--status', script)
        for verb in ('multipass stop', 'multipass start', 'multipass delete', 'systemctl restart', '--arcbuild'):
            self.assertNotIn(verb, script)


if __name__ == '__main__':
    unittest.main()
