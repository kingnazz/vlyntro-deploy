import io
import unittest

import protocol
import vault
from protocol import Identity, ProtocolError

NOW = 1_790_000_000


class EnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.agent = Identity()
        self.controller = Identity()

    def test_round_trip_and_replay_protection(self):
        envelope = protocol.seal(self.agent, 'core-01', 7, 'telemetry', {'cpu': 3}, now=NOW)
        self.assertEqual(protocol.open_envelope(envelope, self.agent.sign_public, 6, now=NOW)['body'], {'cpu': 3})
        for last in (7, 8):
            with self.subTest(last=last), self.assertRaisesRegex(ProtocolError, 'Replayed'):
                protocol.open_envelope(envelope, self.agent.sign_public, last, now=NOW)

    def test_time_window_tamper_and_wrong_key(self):
        envelope = protocol.seal(self.agent, 'core-01', 1, 'poll', {}, now=NOW)
        with self.assertRaisesRegex(ProtocolError, 'time window'):
            protocol.open_envelope(envelope, self.agent.sign_public, 0, now=NOW + 600)
        for change in ({'body': {'cpu': 99}}, {'kind': 'result'}, {'agent': 'other'}, {'seq': 2}):
            with self.subTest(change=change), self.assertRaises(ProtocolError):
                protocol.open_envelope({**envelope, **change}, self.agent.sign_public, 0, now=NOW)
        with self.assertRaises(ProtocolError):
            protocol.open_envelope(envelope, Identity().sign_public, 0, now=NOW)
        with self.assertRaises(ProtocolError):
            protocol.open_envelope({**envelope, 'extra': 1}, self.agent.sign_public, 0, now=NOW)

    def test_signatures_are_domain_separated(self):
        command = protocol.sign_command(self.controller, 'core-01', 'b' * 32, 'restart', 'app', {}, now=NOW)
        # Re-labelling a command as an agent envelope must not verify under either domain.
        forged = {'v': 1, 'agent': 'core-01', 'seq': 1, 'ts': NOW, 'nonce': 'a' * 32, 'kind': 'poll',
                  'body': {}, 'sig': command['sig']}
        with self.assertRaises(ProtocolError):
            protocol.open_envelope(forged, self.controller.sign_public, 0, now=NOW)

    def test_command_addressing_and_expiry(self):
        command = protocol.sign_command(self.controller, 'core-01', 'b' * 32, 'restart', 'app', {'x': 1}, now=NOW)
        self.assertEqual(protocol.verify_command(command, self.controller.sign_public, 'core-01', now=NOW)['args'], {'x': 1})
        with self.assertRaisesRegex(ProtocolError, 'addressed'):
            protocol.verify_command(command, self.controller.sign_public, 'arcsales-01', now=NOW)
        with self.assertRaisesRegex(ProtocolError, 'expired'):
            protocol.verify_command(command, self.controller.sign_public, 'core-01', now=NOW + 601)
        with self.assertRaises(ProtocolError):
            protocol.verify_command({**command, 'action': 'delete'}, self.controller.sign_public, 'core-01', now=NOW)
        with self.assertRaises(ProtocolError):
            protocol.verify_command(command, self.agent.sign_public, 'core-01', now=NOW)

    def test_enrollment_requires_code_and_key_possession(self):
        code = protocol.enrollment_code()
        request = protocol.enrollment_request(self.agent, 'core-01', code, {'cpus': 4}, now=NOW)
        verifier = protocol.code_verifier(code)
        self.assertEqual(protocol.open_enrollment(request, verifier, now=NOW)['sign_key'], self.agent.sign_public)
        self.assertNotIn(code, str(request))
        with self.assertRaisesRegex(ProtocolError, 'code'):
            protocol.open_enrollment(request, protocol.code_verifier('wrong'), now=NOW)
        # Swapping in an attacker key invalidates the code proof.
        with self.assertRaises(ProtocolError):
            protocol.open_enrollment({**request, 'sign_key': Identity().sign_public}, verifier, now=NOW)
        with self.assertRaises(ProtocolError):
            protocol.open_enrollment(request, verifier, now=NOW + 3600)

    def test_identity_export_and_fingerprint(self):
        restored = Identity.load(self.agent.export())
        self.assertEqual(restored.sign_public, self.agent.sign_public)
        self.assertEqual(restored.box_public, self.agent.box_public)
        self.assertRegex(protocol.fingerprint(self.agent.sign_public), r'^([0-9a-f]{4}-){7}[0-9a-f]{4}$')
        with self.assertRaises(ProtocolError):
            protocol.unb64('not base64!')


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.recovery = vault.load_private(vault.generate_recovery_key()[0])
        self.controller = vault.load_private(vault.generate_recovery_key()[0])
        self.context = {'backup': 'a' * 32, 'file': 'database.dump'}

    def encrypt(self, data, recipients=None):
        output = io.BytesIO()
        recipients = recipients or [self.controller.public_key(), self.recovery.public_key()]
        result = vault.encrypt_stream(io.BytesIO(data), output, recipients, self.context)
        return output.getvalue(), result

    def test_sizes_and_any_recipient(self):
        for size in (0, 1, vault.CHUNK - 1, vault.CHUNK, vault.CHUNK + 1, 2 * vault.CHUNK + 5):
            with self.subTest(size=size):
                data = bytes(range(256)) * (size // 256) + bytes(size % 256)
                blob, result = self.encrypt(data)
                self.assertEqual(result['plain_bytes'], size)
                for key in (self.controller, self.recovery):
                    plain, header = vault.open_bytes(blob, key, context=self.context)
                    self.assertEqual(plain, data)
                self.assertEqual(header['context'], self.context)

    def test_rejects_truncation_reordering_and_header_edits(self):
        data = b'x' * (2 * vault.CHUNK + 10)
        blob, _ = self.encrypt(data)
        _, preamble = vault.read_header(io.BytesIO(blob))
        body = blob[len(preamble):]
        size = vault.CHUNK + vault.TAG
        chunks = [body[:size], body[size:2 * size], body[2 * size:]]
        cases = {
            'drop last chunk': preamble + chunks[0] + chunks[1],
            'swap chunks': preamble + chunks[1] + chunks[0] + chunks[2],
            'append chunk': blob + chunks[2],
            'flip a bit': blob[:-1] + bytes([blob[-1] ^ 1]),
            'empty body': preamble,
        }
        for name, sample in cases.items():
            with self.subTest(name), self.assertRaises(vault.VaultError):
                vault.open_bytes(sample, self.controller)
        header, _ = vault.read_header(io.BytesIO(blob))
        rewritten = vault._header_bytes({**header, 'context': {'backup': 'b' * 32, 'file': 'database.dump'}})
        with self.assertRaises(vault.VaultError):
            vault.open_bytes(rewritten + body, self.controller)
        with self.assertRaisesRegex(vault.VaultError, 'context'):
            vault.open_bytes(blob, self.controller, context={'backup': 'other'})

    def test_non_recipient_and_key_grant(self):
        agent = vault.load_private(vault.generate_recovery_key()[0])
        blob, result = self.encrypt(b'secret dump')
        with self.assertRaisesRegex(vault.VaultError, 'recipient'):
            vault.open_bytes(blob, agent)
        # The controller re-wraps the data key for one agent without exposing it in transit.
        grant = vault.wrap_key(vault.data_key_for(result['header'], self.controller), agent.public_key())
        self.assertEqual(vault.open_bytes(blob, data_key=vault.unwrap_key(grant, agent))[0], b'secret dump')
        with self.assertRaises(vault.VaultError):
            vault.unwrap_key(grant, self.recovery)


if __name__ == '__main__':
    unittest.main()
