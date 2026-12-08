"""Phase 7 adversarial review: regression tests for each confirmed finding."""
import json
import unittest
from unittest.mock import patch

import instances
import package
import runtime
from control import ControlError
from test_applications import Base, site


class PackageNameOwnership(Base):
    """M1: another repository must not publish a "newer version" of an application it does not own."""

    def test_a_second_source_cannot_reuse_an_existing_package_name(self):
        self.services.files[('kingnazz', 'reference-site')] = site()
        self.h.request('source-connect', owner='kingnazz', repo='reference-site')
        hostile = site('9.9.9', repository='someone/other-site')
        self.services.files[('someone', 'other-site')] = hostile
        with self.assertRaisesRegex(ControlError, 'belongs to another source'):
            self.h.request('source-connect', owner='someone', repo='other-site')
        with self.assertRaisesRegex(ControlError, 'belongs to another source'):
            self.h.request('template-register', manifest=json.dumps(hostile))
        self.assertEqual(['1.0.0'], [item['version'] for item in __import__('applications').versions(self.h.executor, 'reference-site')])

    def test_the_agent_refuses_an_update_from_another_source(self):
        current, hostile = package.validate(site()), package.validate(site('9.9.9', repository='someone/other-site'))
        section = {'root': '/nonexistent'}
        agent = type('Agent', (), {'policy': lambda self: {'packages': section}})()
        with patch('instances.load', return_value=(None, current, {'profile': 'production', 'project': 'site-x'}, {})):
            with self.assertRaisesRegex(ControlError, 'same source repository'):
                instances.upgrade(agent, {'project': 'site-x', 'job': 'j' * 32, 'args': {'manifest': hostile}}, {})


class LogRedaction(unittest.TestCase):
    """L1: multi-line keys and bare tokens never reach the operator's log view."""

    def test_pem_blocks_and_bare_tokens_are_removed(self):
        body = 'MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7'
        tokens = ['ghp_' + 'A' * 36, 'sk-ant-' + 'b' * 40, 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig',
                  'AKIA' + 'Q' * 16, 'sk_live_' + 'c' * 24]
        raw = '\n'.join(['starting', '-----BEGIN PRIVATE KEY-----', body, body, '-----END PRIVATE KEY-----', 'ready'] +
                        [f'connected with {token} ok' for token in tokens]).encode()
        shown = runtime.redact_logs(raw)
        self.assertNotIn(body, shown)
        for token in tokens:
            self.assertNotIn(token, shown)
        self.assertEqual(['starting', '[sensitive block omitted]', 'ready'], shown.splitlines()[:3])
        self.assertIn('connected with [redacted] ok', shown)

    def test_ordinary_lines_are_kept(self):
        self.assertEqual('GET /health 200\nlistening on :3000', runtime.redact_logs(b'GET /health 200\nlistening on :3000'))


class EnvironmentFiles(unittest.TestCase):
    """L2: a value restored from a recovery point cannot add lines to an env file."""

    def test_restored_database_password_must_be_generated_hex(self):
        manifest = {'database': {'user': 'app', 'name': 'app'}}
        for bad in ('abc\nPOSTGRES_HOST_AUTH_METHOD=trust', "x' y", ''):
            with self.subTest(bad=bad), self.assertRaises(ControlError):
                package.database_env(manifest, {'__db_password': bad})
        self.assertEqual('a' * 64, package.database_env(manifest, {'__db_password': 'a' * 64})['POSTGRES_PASSWORD'])

    def test_env_file_refuses_line_breaks_and_quotes(self):
        for value in ('a\nB=c', "it's", 'a\rb', 'a\x00b'):
            with self.subTest(value=value), self.assertRaises(ControlError):
                package.env_file({'NAME': value})
        self.assertEqual("NAME='value'\n", package.env_file({'NAME': 'value'}))


if __name__ == '__main__':
    unittest.main()
