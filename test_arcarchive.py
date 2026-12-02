import contextlib
import hashlib
import io
import json
import pathlib
import tarfile
import tempfile
import unittest

import arcarchive


def facts(**overrides):
    return {'ubuntu_version': '24.04', 'architecture': 'x86_64', 'memory_bytes': 4 * 1024 ** 3,
            'available_bytes': 200 * 10 ** 9, 'capacity_bytes': 100 * 10 ** 9,
            'public_address': '1.1.1.1', 'dns_addresses': ['1.1.1.1'],
            'listening_ports': [22], 'existing_application': False, 'existing_archive_data': False,
            'dedicated': True, 'host_key_verified': True, **overrides}


class ApplianceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = pathlib.Path(self.directory.name) / 'candidate.tar.gz'

    def make_archive(self, *, version=b'0.2.1\n', inner=None, extra=None):
        files = {f: b'fixture' for f in arcarchive.REQUIRED if f != 'SHA256SUMS'}
        files['VERSION'] = version
        if inner is None:
            inner = ''.join(f'{hashlib.sha256(content).hexdigest()}  ./{name}\n'
                            for name, content in sorted(files.items())).encode()
        files['SHA256SUMS'] = inner
        with tarfile.open(self.path, 'w:gz') as archive:
            root = 'arcarchive-appliance-0.2.1-linux-x64'
            for name, content in files.items():
                info = tarfile.TarInfo(root + '/' + name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
            if extra:
                archive.addfile(extra)
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_verified_release_only_marks_rehearsal_passed(self):
        package = arcarchive.verify_release(self.path, '0.2.1', self.make_archive())
        result = arcarchive.report(package, facts())
        self.assertEqual(result['isolated_rehearsal_preflight'], 'passed')
        self.assertTrue(result['package_checked'])
        self.assertFalse(result['customer_ready'])

    def test_outer_digest_mismatch_stops_before_inspection(self):
        self.make_archive()
        with self.assertRaisesRegex(arcarchive.PreflightError, 'SHA-256 mismatch'):
            arcarchive.verify_release(self.path, '0.2.1', 'a' * 64)

    def test_changed_inner_checksum_rejected_even_with_outer_pin(self):
        digest = self.make_archive(inner=b'0' * 64 + b'  ./VERSION\n')
        with self.assertRaisesRegex(arcarchive.PreflightError, 'Inner checksums'):
            arcarchive.verify_release(self.path, '0.2.1', digest)

    def test_version_mismatch_rejected(self):
        with self.assertRaisesRegex(arcarchive.PreflightError, 'version'):
            arcarchive.verify_release(self.path, '0.2.1', self.make_archive(version=b'0.2.0\n'))

    def test_symlink_path_escape_and_duplicate_entries_rejected(self):
        for name, entry_type in [('arcarchive-appliance-0.2.1-linux-x64/bin/link', tarfile.SYMTYPE),
                                 ('arcarchive-appliance-0.2.1-linux-x64/../escape', tarfile.REGTYPE),
                                 ('arcarchive-appliance-0.2.1-linux-x64/VERSION', tarfile.REGTYPE)]:
            with self.subTest(name=name):
                entry = tarfile.TarInfo(name)
                entry.type = entry_type
                entry.linkname = '/etc/passwd'
                with self.assertRaisesRegex(arcarchive.PreflightError, 'package path|regular files'):
                    arcarchive.verify_release(self.path, '0.2.1', self.make_archive(extra=entry))

    def test_refuses_shared_host_existing_data_and_unverified_identity(self):
        blockers = arcarchive.host_blockers(facts(dedicated=False, existing_application=True,
                                                 existing_archive_data=True, host_key_verified=False))
        self.assertIn('Target is not a clean, dedicated VPS.', blockers)
        self.assertTrue(any('host key' in item for item in blockers))

    def test_refuses_capacity_port_os_and_inconsistent_dns(self):
        blockers = arcarchive.host_blockers(facts(ubuntu_version='22.04', architecture='arm64',
            memory_bytes=10, available_bytes=100 * 10 ** 9, listening_ports=[22, 443],
            dns_addresses=['1.1.1.1', '8.8.8.8']))
        self.assertEqual(len(blockers), 5)

    def test_facts_fail_closed_when_incomplete_or_wrong_type(self):
        incomplete = facts()
        del incomplete['existing_archive_data']
        for malformed in [incomplete, facts(host_key_verified='true'), facts(capacity_bytes=True),
                          facts(public_address=''), facts(listening_ports=['443'])]:
            with self.subTest(malformed=malformed):
                with self.assertRaises(arcarchive.PreflightError):
                    arcarchive.host_blockers(malformed)

    def test_cli_refuses_blocked_host_and_never_marks_customer_ready(self):
        digest = self.make_archive()
        observation = self.path.with_suffix('.json')
        observation.write_text(json.dumps(facts(existing_archive_data=True)))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = arcarchive.main([str(self.path), '--version', '0.2.1', '--sha256', digest,
                                    '--host-facts', str(observation)])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(result['isolated_rehearsal_preflight'], 'blocked')
        self.assertFalse(result['customer_ready'])
