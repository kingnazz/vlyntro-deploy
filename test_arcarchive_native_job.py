import base64
import copy
import unittest
from unittest.mock import patch

import arcarchive
import arcarchive_native_job as job


def key(byte):
    return 'ssh-ed25519 ' + base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes([byte]) * 32).decode()


def plan():
    host = key(1)
    return {'address': '1.1.1.1', 'management_ip': '8.8.8.8', 'hostname': 'pilot.example.com',
            'version': '0.2.1', 'sha256': 'a' * 64, 'capacity_gb': 20, 'host_key': host,
            'host_fingerprint': job.key_fingerprint(host), 'root_public': key(2), 'support_public': key(3),
            'expires': 1100, 'acme_email': 'ops@example.com', 'intake_revision': 1}


class NativeJobTests(unittest.TestCase):
    def test_pin_and_expiry(self):
        value = plan()
        self.assertEqual(job.validate(value, now=1000), value)
        for changes in ({'host_fingerprint': 'SHA256:wrong'}, {'expires': 999}, {'expires': 2801},
                        {'address': '127.0.0.1'}, {'support_public': value['root_public']},
                        {'hostname': 'x.example.com;id'}, {'capacity_gb': True}, {'version': '0.2.2'}):
            with self.subTest(changes=changes), self.assertRaises(arcarchive.PreflightError):
                job.validate({**value, **changes}, now=1000)

    def test_approval_binds_every_field(self):
        value = plan()
        original = job.approval(value)
        for field in value:
            changed = copy.deepcopy(value)
            changed[field] = str(changed[field]) + 'x'
            self.assertNotEqual(job.approval(changed), original)

    def test_root_key_and_ssh_are_restricted(self):
        value = plan()
        line = job.root_line(value)
        self.assertTrue(line.startswith('restrict,from="8.8.8.8/32",expiry-time="'))
        self.assertIn(value['root_public'], line)
        args = job.ssh_args(value, '/tmp/known', '/tmp/key', 'root')
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertIn('GlobalKnownHostsFile=/dev/null', args)
        self.assertIn('IdentityAgent=none', args)
        self.assertIn('root@1.1.1.1', args)
        with self.assertRaises(arcarchive.PreflightError):
            job.ssh_args(value, '/tmp/known', '/tmp/key', 'other')

    def test_dns_must_be_exact(self):
        with patch('socket.getaddrinfo', return_value=[(None, None, None, None, ('1.1.1.1', 443))]):
            job.verify_dns(plan())
        with patch('socket.getaddrinfo', return_value=[(None, None, None, None, ('::1', 443))]):
            with self.assertRaises(arcarchive.PreflightError):
                job.verify_dns(plan())

    def test_https_refuses_wrong_appliance(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.status = 200
        response.getheader.return_value = 'max-age=31536000'
        response.read.return_value = b'{"applianceId":"other"}'
        with patch.object(job, 'verify_dns'), patch.object(job, 'PinnedHTTPS') as conn:
            conn.return_value.getresponse.return_value = response
            with self.assertRaises(arcarchive.PreflightError):
                job.verify_https(plan(), 'expected')
            self.assertEqual(conn.return_value.close.call_count, 2)

    def test_wrong_approval_never_connects(self):
        with patch('time.time', return_value=1000), patch('subprocess.run') as call:
            with self.assertRaises(arcarchive.PreflightError):
                job.run(plan(), 'unused', 'unused', 'unused', 'unused', 'wrong')
            call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
