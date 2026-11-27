"""Streaming authenticated encryption for backups, transfers and secrets.

Format: MAGIC, a 4-byte big-endian header length, a canonical JSON header,
then ChaCha20-Poly1305 chunks using the STREAM construction. Each file has a
random data key that is wrapped separately for every recipient's X25519
public key. Chunk nonces carry a counter and a final-chunk flag, and every
chunk authenticates the header digest, so reordering, truncation, extension
and header edits (including the recipient list and context) are rejected.
"""
import hashlib
import json
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from protocol import b64, canonical, unb64

MAGIC = b'VLYNTRO-VAULT-1\n'
ALGORITHM = 'x25519-hkdf-sha256+chacha20poly1305-stream'
CHUNK = 1024 * 1024
TAG = 16
MAX_HEADER = 64 * 1024
WRAP_INFO = b'vlyntro-vault-v1 key wrap'


class VaultError(Exception):
    pass


def _public(key):
    if isinstance(key, X25519PublicKey):
        return key
    return X25519PublicKey.from_public_bytes(unb64(key, 32))


def _raw_public(key):
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id(public):
    return hashlib.sha256(_raw_public(_public(public))).hexdigest()[:16]


def _kek(shared, ephemeral, recipient):
    return HKDF(hashes.SHA256(), 32, salt=ephemeral + recipient, info=WRAP_INFO).derive(shared)


def wrap_key(data_key, recipient):
    """Encrypt a data key to one recipient. A fresh ephemeral key makes the zero nonce safe."""
    recipient = _public(recipient)
    ephemeral = X25519PrivateKey.generate()
    epk, rpk = _raw_public(ephemeral.public_key()), _raw_public(recipient)
    sealed = ChaCha20Poly1305(_kek(ephemeral.exchange(recipient), epk, rpk)).encrypt(bytes(12), data_key, WRAP_INFO)
    return {'kid': key_id(recipient), 'epk': b64(epk), 'key': b64(sealed)}


def unwrap_key(grant, private):
    try:
        epk = unb64(grant['epk'], 32)
        rpk = _raw_public(private.public_key())
        shared = private.exchange(X25519PublicKey.from_public_bytes(epk))
        return ChaCha20Poly1305(_kek(shared, epk, rpk)).decrypt(bytes(12), unb64(grant['key'], 48), WRAP_INFO)
    except (InvalidTag, ValueError, KeyError, TypeError) as error:
        raise VaultError('This key cannot open the file') from error


def _nonce(prefix, counter, final):
    if counter >= 2 ** 32:
        raise VaultError('File exceeds the chunk counter')
    return prefix + struct.pack('>I', counter) + (b'\x01' if final else b'\x00')


def _header_bytes(header):
    raw = canonical(header)
    if len(raw) > MAX_HEADER:
        raise VaultError('Header too large')
    return MAGIC + struct.pack('>I', len(raw)) + raw


def encrypt_stream(source, destination, recipients, context):
    """Encrypt a binary stream. Returns plaintext and ciphertext digests and sizes."""
    if not recipients:
        raise VaultError('At least one recipient is required')
    data_key = ChaCha20Poly1305.generate_key()
    prefix = os.urandom(7)
    header = {'v': 1, 'alg': ALGORITHM, 'chunk': CHUNK, 'prefix': b64(prefix), 'context': context,
              'recipients': [wrap_key(data_key, recipient) for recipient in recipients]}
    preamble = _header_bytes(header)
    aad = hashlib.sha256(preamble).digest()
    aead = ChaCha20Poly1305(data_key)
    plain_digest, cipher_digest = hashlib.sha256(), hashlib.sha256(preamble)
    destination.write(preamble)
    plain_size, cipher_size, counter = 0, len(preamble), 0
    current = source.read(CHUNK)
    while True:
        following = source.read(CHUNK) if len(current) == CHUNK else b''
        final = not following
        block = aead.encrypt(_nonce(prefix, counter, final), current, aad)
        destination.write(block)
        plain_digest.update(current)
        cipher_digest.update(block)
        plain_size += len(current)
        cipher_size += len(block)
        counter += 1
        if final:
            break
        current = following
    return {'header': header, 'plain_sha256': plain_digest.hexdigest(), 'plain_bytes': plain_size,
            'cipher_sha256': cipher_digest.hexdigest(), 'cipher_bytes': cipher_size}


def read_header(source):
    if source.read(len(MAGIC)) != MAGIC:
        raise VaultError('Not a Vlyntro vault file')
    length = source.read(4)
    if len(length) != 4 or not 0 < struct.unpack('>I', length)[0] <= MAX_HEADER:
        raise VaultError('Invalid vault header')
    raw = source.read(struct.unpack('>I', length)[0])
    try:
        header = json.loads(raw)
    except ValueError as error:
        raise VaultError('Invalid vault header') from error
    if (not isinstance(header, dict) or header.get('v') != 1 or header.get('alg') != ALGORITHM
            or header.get('chunk') != CHUNK or canonical(header) != raw):
        raise VaultError('Unsupported vault header')
    return header, MAGIC + length + raw


def data_key_for(header, private):
    wanted = key_id(private.public_key())
    for grant in header.get('recipients', []):
        if isinstance(grant, dict) and grant.get('kid') == wanted:
            return unwrap_key(grant, private)
    raise VaultError('This key is not a recipient of the file')


def decrypt_stream(source, destination, private=None, data_key=None, context=None):
    """Decrypt and authenticate. Output is only trustworthy once this returns without error.

    Callers that write into a live destination must decrypt to a temporary
    location first and promote it only after success.
    """
    header, preamble = read_header(source)
    if context is not None and header.get('context') != context:
        raise VaultError('File context does not match the expected backup')
    if data_key is None:
        data_key = data_key_for(header, private)
    prefix = unb64(header['prefix'], 7)
    aad = hashlib.sha256(preamble).digest()
    aead = ChaCha20Poly1305(data_key)
    digest, size, counter = hashlib.sha256(), 0, 0
    current = source.read(CHUNK + TAG)
    if not current:
        raise VaultError('Vault file is truncated')
    while True:
        following = source.read(CHUNK + TAG) if len(current) == CHUNK + TAG else b''
        final = not following
        try:
            plain = aead.decrypt(_nonce(prefix, counter, final), current, aad)
        except InvalidTag as error:
            raise VaultError('Vault file failed authentication') from error
        destination.write(plain)
        digest.update(plain)
        size += len(plain)
        counter += 1
        if final:
            break
        current = following
    return {'header': header, 'plain_sha256': digest.hexdigest(), 'plain_bytes': size}


def seal_bytes(data, recipients, context):
    import io
    output = io.BytesIO()
    encrypt_stream(io.BytesIO(data), output, recipients, context)
    return output.getvalue()


def open_bytes(blob, private=None, data_key=None, context=None, limit=16 * 1024 * 1024):
    import io
    if len(blob) > limit + MAX_HEADER + 1024:
        raise VaultError('Sealed value exceeds the size limit')
    output = io.BytesIO()
    result = decrypt_stream(io.BytesIO(blob), output, private, data_key, context)
    return output.getvalue(), result['header']


def generate_recovery_key():
    """Return (private_raw_b64, public_b64) for an offline recovery recipient."""
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    return b64(raw), b64(_raw_public(key.public_key()))


def load_private(raw_b64):
    return X25519PrivateKey.from_private_bytes(unb64(raw_b64, 32))
