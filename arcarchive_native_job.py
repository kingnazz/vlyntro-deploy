"""Operator-workstation runner for a single disposable native ArcArchive VPS.

Not a controller route. No fleet mutation, DNS writes, mail, or customer readiness.
Only run after explicit authorization for a fresh isolated target.
"""
import argparse
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import time

import arcarchive

REMOTE = Path(__file__).with_name('arcarchive_native_remote.py')
FIELDS = {'address', 'hostname', 'version', 'sha256', 'capacity_gb', 'management_ip',
          'host_key', 'host_fingerprint', 'root_public', 'support_public', 'expires',
          'acme_email', 'intake_revision'}
KEY = re.compile(r'ssh-ed25519 ([A-Za-z0-9+/]+={0,2})')
HOST = re.compile(r'(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
EMAIL = re.compile(r'[A-Za-z0-9._+%-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}')
SUPPORT_USER = 'arcarchive-support'


def require(ok, message):
    if not ok:
        raise arcarchive.PreflightError(message)


def public_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, TypeError) as error:
        raise arcarchive.PreflightError('Use a literal public IPv4 address.') from error
    require(address.is_global and not address.is_multicast and str(address) == value,
            'Use a canonical, routable public IPv4 address.')
    return value


def key_fingerprint(key):
    match = KEY.fullmatch(key) if isinstance(key, str) else None
    require(match, 'Expected one plain Ed25519 public key, without options or comment.')
    try:
        blob = base64.b64decode(match[1], validate=True)
    except ValueError as error:
        raise arcarchive.PreflightError('Invalid SSH key.') from error
    require(len(blob) == 51 and blob[:19] == b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20',
            'Invalid Ed25519 key structure.')
    return 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')


def validate(plan, now=None):
    now = int(time.time()) if now is None else now
    require(isinstance(plan, dict) and set(plan) == FIELDS, 'Incomplete or unexpected pilot plan.')
    for field in ('address', 'management_ip'):
        public_ipv4(plan[field])
    require(plan['address'] != plan['management_ip'], 'Management address must differ from target.')
    require(isinstance(plan['hostname'], str) and HOST.fullmatch(plan['hostname'])
            and not plan['hostname'].endswith(('.test', '.invalid', '.local', '.example')),
            'Use the approved, existing pilot DNS hostname.')
    require(plan['version'] == '0.2.1' and isinstance(plan['sha256'], str)
            and arcarchive.DIGEST.fullmatch(plan['sha256']), 'Only the pinned 0.2.1 pilot release is supported.')
    require(type(plan['capacity_gb']) is int and 1 <= plan['capacity_gb'] <= 1_000_000,
            'Invalid contracted decimal GB.')
    require(type(plan['intake_revision']) is int and plan['intake_revision'] > 0, 'Require an intake revision.')
    require(type(plan['expires']) is int and now < plan['expires'] <= now + 1800,
            'Temporary root key must expire within 30 minutes.')
    require(isinstance(plan['acme_email'], str) and EMAIL.fullmatch(plan['acme_email']),
            'Require an operator ACME contact, not a customer invitation.')
    require(hmac.compare_digest(key_fingerprint(plan['host_key']), str(plan['host_fingerprint'])),
            'Host key does not match the independently confirmed provider-console fingerprint.')
    keys = {key_fingerprint(plan[field]) for field in ('host_key', 'root_public', 'support_public')}
    require(len(keys) == 3, 'Use distinct host, temporary root and scoped support keys.')
    return plan


def approval(plan):
    return 'INSTALL DISPOSABLE ' + hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def root_line(plan):
    expiry = time.strftime('%Y%m%d%H%M%SZ', time.gmtime(plan['expires']))
    return ('restrict,from="' + plan['management_ip'] + '/32",expiry-time="' + expiry + '" '
            + plan['root_public'] + ' vlyntro-arcarchive-once')


def verify_dns(plan):
    addresses = {item[4][0] for item in socket.getaddrinfo(plan['hostname'], 443, type=socket.SOCK_STREAM)}
    require(addresses == {plan['address']}, 'DNS must already resolve exclusively to this VPS.')


def private_key_matches(path, expected):
    path = Path(path)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            'Use a private, operator-owned SSH key file (0600).')
    result = subprocess.run(['ssh-keygen', '-y', '-P', '', '-f', str(path.resolve())],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    require(result.returncode == 0 and ' '.join(result.stdout.split()[:2]) == expected,
            'SSH identity does not match the approved public key.')


def ssh_args(plan, known, key, user):
    require(user in ('root', SUPPORT_USER), 'Unexpected SSH identity.')
    return ['ssh', '-F', '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'IdentityAgent=none', '-o', 'CertificateFile=none', '-o', 'StrictHostKeyChecking=yes', '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', f'UserKnownHostsFile={known}', '-o', 'HostKeyAlgorithms=ssh-ed25519',
            '-o', 'UpdateHostKeys=no', '-o', 'VerifyHostKeyDNS=no', '-o', 'ClearAllForwardings=yes',
            '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
            '-o', 'PasswordAuthentication=no', '-o', 'KbdInteractiveAuthentication=no',
            '-i', str(Path(key).resolve()), '-p', '22', f'{user}@{plan["address"]}']


class PinnedHTTPS(http.client.HTTPSConnection):
    """Direct pinned address with normal public CA and hostname validation."""
    def __init__(self, plan):
        super().__init__(plan['hostname'], timeout=15, context=ssl.create_default_context())
        self.address = plan['address']

    def connect(self):
        raw = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def verify_https(plan, appliance_id):
    verify_dns(plan)
    for path in ('/healthz', '/.well-known/arcarchive.json'):
        connection = PinnedHTTPS(plan)
        try:
            connection.request('GET', path, headers={'Accept': 'application/json'})
            response = connection.getresponse()
            require(response.status == 200, 'Public HTTPS probe did not return 200.')
            require(response.getheader('Strict-Transport-Security'), 'Public HTTPS is missing HSTS.')
            body = response.read(65537)
            require(len(body) <= 65536, 'Public HTTPS response exceeds limit.')
            if path != '/healthz':
                require(json.loads(body).get('applianceId') == appliance_id,
                        'Public discovery does not identify the installed appliance.')
        finally:
            connection.close()
    return True


def run(plan, archive, root_key, support_key, journal, confirmation):
    validate(plan)
    require(hmac.compare_digest(confirmation, approval(plan)), 'Approval must match this exact pilot plan.')
    private_key_matches(root_key, plan['root_public'])
    private_key_matches(support_key, plan['support_public'])
    verify_dns(plan)
    # Copy first, then verify the private snapshot that will actually be transferred.
    # No arbitrary remote URL or executable path is accepted.
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        candidate = scratch / 'release.tar.gz'
        with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
            info = os.fstat(source.fileno())
            require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= arcarchive.MAX_COMPRESSED,
                    'Expected a bounded regular release file.')
            with candidate.open('xb') as dest:
                left = arcarchive.MAX_COMPRESSED + 1
                while left and (block := source.read(min(left, 1024 * 1024))):
                    dest.write(block)
                    left -= len(block)
                require(left > 0, 'Release exceeds size limit.')
        arcarchive.verify_release(candidate, plan['version'], plan['sha256'])
        known = scratch / 'known_hosts'
        known.write_text(plan['address'] + ' ' + plan['host_key'] + '\n')
        # Exclusive durable intent. Never rerun an unknown installation automatically.
        # Keep this journal on trusted persistent local storage; do not delete to retry.
        journal = Path(journal)
        require(journal.name == plan['address'] + '.jsonl', 'Use the per-target journal named <IPv4>.jsonl.')
        with os.fdopen(os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w') as record:
            record.write(json.dumps({'state': 'install outcome unknown', 'approval': approval(plan)}) + '\n')
            record.flush()
            os.fsync(record.fileno())
            parent = os.open(journal.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            header = {**plan, 'root_line': root_line(plan), 'size': candidate.stat().st_size}
            result = {'state': 'needs review', 'root_key_removed': False, 'support_verified': False,
                      'installer_verified': False, 'root_login_denied': False, 'public_https_verified': False,
                      'capacity_verified': False, 'customer_ready': False, 'invitation_allowed': False}
            try:
                validate(plan)
                with tempfile.TemporaryFile() as payload, tempfile.TemporaryFile() as output:
                    payload.write(json.dumps(header).encode() + b'\n')
                    with candidate.open('rb') as source:
                        shutil.copyfileobj(source, payload)
                    payload.seek(0)
                    remote = 'exec /usr/bin/python3 -c ' + shlex.quote(REMOTE.read_text())
                    completed = subprocess.run(ssh_args(plan, known, root_key, 'root') + [remote],
                                               stdin=payload, stdout=output, stderr=subprocess.DEVNULL,
                                               timeout=2400)
                    output.seek(0)
                    markers = output.read(4096).decode('ascii', errors='replace').splitlines()
                result['root_key_removed'] = 'ROOT_KEY_REMOVED' in markers
                result['installer_verified'] = completed.returncode == 0 and 'INSTALLER_VERIFIED' in markers
                if result['root_key_removed'] and result['installer_verified']:
                    support = subprocess.run(ssh_args(plan, known, support_key, SUPPORT_USER) + ['status'],
                                             stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
                    result['support_verified'] = support.returncode == 0 and support.stdout == b'SUPPORT_OK\n'
                    if result['support_verified']:
                        denied = subprocess.run(ssh_args(plan, known, support_key, SUPPORT_USER) + ['not-status'],
                                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
                        result['support_verified'] = denied.returncode == 1
                        root = subprocess.run(ssh_args(plan, known, root_key, 'root') + ['true'],
                                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
                        result['root_login_denied'] = root.returncode == 255 and b'Permission denied' in root.stderr
                        ids = [line.split(' ', 1)[1] for line in markers if line.startswith('APPLIANCE_ID ')]
                        result['capacity_verified'] = 'CAPACITY_OK' in markers
                        if result['support_verified'] and result['root_login_denied'] and result['capacity_verified']:
                            require(len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ids[0]),
                                    'Missing verified appliance identity.')
                            result['public_https_verified'] = verify_https(plan, ids[0])
                            result['state'] = 'installed; acceptance pending'
            except (OSError, ValueError, AttributeError, http.client.HTTPException, subprocess.SubprocessError):
                # No arbitrary remote stderr or tokens in controller output or audit.
                pass
            record.write(json.dumps(result, sort_keys=True) + '\n')
            record.flush()
            os.fsync(record.fileno())
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--root-key', type=Path)
    parser.add_argument('--support-key', type=Path)
    parser.add_argument('--journal', type=Path)
    parser.add_argument('--approve')
    args = parser.parse_args()
    with args.plan.open('rb') as stream:
        plan = validate(json.loads(stream.read(65537)))
    if args.approve is None:
        print(json.dumps({'approval': approval(plan), 'provider_authorized_key': root_line(plan),
                          'customer_ready': False}, indent=2))
        return
    require(all((args.archive, args.root_key, args.support_key, args.journal)),
            'Provide the pinned archive, two SSH keys and a persistent journal.')
    print(json.dumps(run(plan, args.archive, args.root_key, args.support_key, args.journal, args.approve), indent=2))


if __name__ == '__main__':
    main()
