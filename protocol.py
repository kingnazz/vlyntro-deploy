"""Signed messages between agents and the controller.

Every message is canonical JSON signed with Ed25519 under a domain-separation
prefix, so a signature made for one purpose can never verify for another.
Agents sign envelopes (telemetry, polls, results). The controller signs
commands. Replay protection combines a clock window, a strictly increasing
per-agent sequence and a random nonce.
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

AGENT_DOMAIN = b'vlyntro-agent-envelope-v1\n'
COMMAND_DOMAIN = b'vlyntro-controller-command-v1\n'
ENROLL_DOMAIN = b'vlyntro-agent-enroll-v1\n'
CLOCK_SKEW = 180
MAX_SEQUENCE = 2 ** 53
AGENT_ID = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
TOKEN = re.compile(r'[a-f0-9]{32}')
KINDS = {'telemetry', 'poll', 'result', 'progress', 'blob-put', 'blob-get'}
ENVELOPE_KEYS = {'v', 'agent', 'seq', 'ts', 'nonce', 'kind', 'body', 'sig'}
COMMAND_KEYS = {'v', 'id', 'agent', 'job', 'action', 'project', 'args', 'issued', 'expires', 'sig'}
ENROLL_KEYS = {'v', 'agent', 'ts', 'nonce', 'sign_key', 'box_key', 'host', 'proof', 'sig'}


class ProtocolError(Exception):
    """A message failed validation. The message never reveals which check failed."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()


def b64(raw):
    return base64.b64encode(raw).decode()


def unb64(text, length=None):
    if not isinstance(text, str) or len(text) > 4096:
        raise ProtocolError('Invalid encoding')
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ProtocolError('Invalid encoding') from error
    if length is not None and len(raw) != length:
        raise ProtocolError('Invalid key length')
    return raw


def fingerprint(public_b64):
    """Human-comparable identifier for a public key: eight groups of four hex digits."""
    digest = hashlib.sha256(unb64(public_b64, 32)).hexdigest()[:32]
    return '-'.join(digest[index:index + 4] for index in range(0, 32, 4))


class Identity:
    """An Ed25519 signing key and an X25519 encryption key held by one party."""

    def __init__(self, sign_raw=None, box_raw=None):
        self.sign = Ed25519PrivateKey.from_private_bytes(sign_raw) if sign_raw else Ed25519PrivateKey.generate()
        self.box = X25519PrivateKey.from_private_bytes(box_raw) if box_raw else X25519PrivateKey.generate()

    @staticmethod
    def _raw(key):
        return key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                 serialization.NoEncryption())

    def export(self):
        return {'sign': b64(self._raw(self.sign)), 'box': b64(self._raw(self.box))}

    @classmethod
    def load(cls, data):
        return cls(unb64(data['sign'], 32), unb64(data['box'], 32))

    @property
    def sign_public(self):
        return b64(self.sign.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    @property
    def box_public(self):
        return b64(self.box.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    def signature(self, domain, message):
        return b64(self.sign.sign(domain + canonical(message)))


def verify_signature(public_b64, domain, message, signature):
    try:
        Ed25519PublicKey.from_public_bytes(unb64(public_b64, 32)).verify(unb64(signature, 64), domain + canonical(message))
    except (InvalidSignature, ValueError) as error:
        raise ProtocolError('Signature verification failed') from error


def box_public_key(public_b64):
    return X25519PublicKey.from_public_bytes(unb64(public_b64, 32))


def _check_time(value, now, skew=CLOCK_SKEW):
    if type(value) is not int or abs(value - now) > skew:
        raise ProtocolError('Message outside the accepted time window')


def seal(identity, agent, seq, kind, body, now=None):
    if kind not in KINDS or not AGENT_ID.fullmatch(agent):
        raise ProtocolError('Invalid envelope')
    envelope = {'v': 1, 'agent': agent, 'seq': seq, 'ts': int(now if now is not None else time.time()),
                'nonce': secrets.token_hex(16), 'kind': kind, 'body': body}
    envelope['sig'] = identity.signature(AGENT_DOMAIN, envelope)
    return envelope


def peek_agent(envelope):
    """Return the claimed agent ID so the receiver can look up its key. Not trusted until opened."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get('agent'), str) or not AGENT_ID.fullmatch(envelope['agent']):
        raise ProtocolError('Invalid envelope')
    return envelope['agent']


def open_envelope(envelope, public_b64, last_seq, now=None):
    """Verify an agent envelope. The caller must persist the returned sequence atomically."""
    now = int(now if now is not None else time.time())
    if not isinstance(envelope, dict) or set(envelope) != ENVELOPE_KEYS or envelope['v'] != 1:
        raise ProtocolError('Invalid envelope')
    peek_agent(envelope)
    seq = envelope['seq']
    if type(seq) is not int or not last_seq < seq < MAX_SEQUENCE:
        raise ProtocolError('Replayed or out-of-order envelope')
    _check_time(envelope['ts'], now)
    if not isinstance(envelope['nonce'], str) or not TOKEN.fullmatch(envelope['nonce']):
        raise ProtocolError('Invalid envelope')
    if envelope['kind'] not in KINDS or not isinstance(envelope['body'], dict):
        raise ProtocolError('Invalid envelope')
    unsigned = {key: value for key, value in envelope.items() if key != 'sig'}
    verify_signature(public_b64, AGENT_DOMAIN, unsigned, envelope['sig'])
    return envelope


def sign_command(identity, agent, job, action, project, args, lifetime=600, now=None):
    issued = int(now if now is not None else time.time())
    command = {'v': 1, 'id': secrets.token_hex(16), 'agent': agent, 'job': job, 'action': action,
               'project': project, 'args': args, 'issued': issued, 'expires': issued + lifetime}
    command['sig'] = identity.signature(COMMAND_DOMAIN, command)
    return command


def verify_command(command, controller_public, agent, now=None):
    now = int(now if now is not None else time.time())
    if not isinstance(command, dict) or set(command) != COMMAND_KEYS or command['v'] != 1:
        raise ProtocolError('Invalid command')
    if command['agent'] != agent or not TOKEN.fullmatch(str(command['id'])) or not TOKEN.fullmatch(str(command['job'])):
        raise ProtocolError('Command is not addressed to this agent')
    if not all(isinstance(command[key], str) for key in ('action', 'project')) or not isinstance(command['args'], dict):
        raise ProtocolError('Invalid command')
    if type(command['issued']) is not int or type(command['expires']) is not int:
        raise ProtocolError('Invalid command')
    if command['issued'] > now + CLOCK_SKEW or command['expires'] < now:
        raise ProtocolError('Command expired')
    unsigned = {key: value for key, value in command.items() if key != 'sig'}
    verify_signature(controller_public, COMMAND_DOMAIN, unsigned, command['sig'])
    return command


def enrollment_code():
    return secrets.token_urlsafe(24)


def code_verifier(code):
    return hashlib.sha256(('vlyntro-enroll:' + code).encode()).hexdigest()


def enrollment_request(identity, agent, code, host, now=None):
    request = {'v': 1, 'agent': agent, 'ts': int(now if now is not None else time.time()),
               'nonce': secrets.token_hex(16), 'sign_key': identity.sign_public,
               'box_key': identity.box_public, 'host': host}
    # The proof binds the request to the one-time code without sending the code.
    request['proof'] = hmac.new(bytes.fromhex(code_verifier(code)), ENROLL_DOMAIN + canonical(request),
                                hashlib.sha256).hexdigest()
    request['sig'] = identity.signature(ENROLL_DOMAIN, {key: value for key, value in request.items() if key != 'sig'})
    return request


def open_enrollment(request, verifier, now=None):
    """Check code proof and proof of possession of the new signing key."""
    now = int(now if now is not None else time.time())
    if not isinstance(request, dict) or set(request) != ENROLL_KEYS or request['v'] != 1:
        raise ProtocolError('Invalid enrollment')
    peek_agent(request)
    _check_time(request['ts'], now)
    if not isinstance(request['host'], dict) or not TOKEN.fullmatch(str(request['nonce'])):
        raise ProtocolError('Invalid enrollment')
    unb64(request['sign_key'], 32)
    unb64(request['box_key'], 32)
    unsigned = {key: value for key, value in request.items() if key not in ('proof', 'sig')}
    expected = hmac.new(bytes.fromhex(verifier), ENROLL_DOMAIN + canonical(unsigned), hashlib.sha256).hexdigest()
    if not isinstance(request['proof'], str) or not hmac.compare_digest(expected, request['proof']):
        raise ProtocolError('Enrollment code is invalid')
    verify_signature(request['sign_key'], ENROLL_DOMAIN, {**unsigned, 'proof': request['proof']}, request['sig'])
    return request
