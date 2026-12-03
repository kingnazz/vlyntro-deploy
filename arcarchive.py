"""Read-only acceptance preflight for dedicated, native ArcArchive appliances.

No SSH, extraction, credentials, publication, or installation happens here.
A passing preflight permits an isolated rehearsal, never customer go-live.
"""
import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import stat
import sys
import tarfile

MAX_COMPRESSED = 2 * 1024 ** 3
MAX_EXPANDED = 4 * 1024 ** 3
MAX_MEMBERS = 1024
MAX_FACTS = 64 * 1024
VERSION = re.compile(r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-[a-z0-9.]{1,24})?')
DIGEST = re.compile(r'[a-f0-9]{64}')
SAFE_PART = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}')
REQUIRED = {'VERSION', 'SHA256SUMS', 'install.sh', 'lib/common.sh', 'bin/arcarchive',
            'systemd/arcarchive.service', 'systemd/arcarchive-firewall.service',
            'config/appliance.env.example', 'caddy/Caddyfile.template'}
FACT_KEYS = {'ubuntu_version', 'architecture', 'memory_bytes', 'available_bytes',
             'capacity_bytes', 'public_address', 'dns_addresses', 'listening_ports',
             'existing_application', 'existing_archive_data', 'dedicated', 'host_key_verified'}


class PreflightError(ValueError):
    """Input was not fit for a disposable native appliance rehearsal."""


def check(condition, detail):
    if not condition:
        raise PreflightError(detail)


def sha256(stream):
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
    return digest.hexdigest()


def verify_release(path, version, expected):
    """Check an operator-pinned outer digest, then accept safe regular tar entries only."""
    check(isinstance(version, str) and VERSION.fullmatch(version), 'Invalid pinned version.')
    check(isinstance(expected, str) and DIGEST.fullmatch(expected), 'Invalid pinned SHA-256 digest.')
    root = f'arcarchive-appliance-{version}-linux-x64'
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        meta = os.fstat(stream.fileno())
        check(stat.S_ISREG(meta.st_mode) and 0 < meta.st_size <= MAX_COMPRESSED,
              'Expected a bounded regular appliance archive.')
        check(hmac.compare_digest(sha256(stream), expected), 'Appliance SHA-256 mismatch.')
        stream.seek(0)
        names, hashes, total, actual_version, inner = set(), {}, 0, None, None
        try:
            with tarfile.open(fileobj=stream, mode='r|gz') as archive:
                for member in archive:
                    path_parts = member.name.split('/')
                    check(member.name not in names and len(names) < MAX_MEMBERS and path_parts[0] == root
                          and all(SAFE_PART.fullmatch(part) for part in path_parts),
                          'Unsafe, duplicate, or unexpected package path.')
                    names.add(member.name)
                    check(member.isdir() or member.isreg(), 'Package may contain only regular files and directories.')
                    check(member.size >= 0 and (not member.isdir() or member.size == 0), 'Invalid package member size.')
                    if member.isdir():
                        continue
                    check(len(path_parts) > 1 and not getattr(member, 'sparse', None),
                          'Unexpected or sparse package file.')
                    total += member.size
                    check(total <= MAX_EXPANDED, 'Appliance exceeds expanded size limit.')
                    relative = '/'.join(path_parts[1:])
                    data = archive.extractfile(member)
                    if relative in ('VERSION', 'SHA256SUMS'):
                        check(member.size <= MAX_FACTS, 'Appliance metadata exceeds size limit.')
                        raw = data.read()
                        if relative == 'VERSION':
                            actual_version = raw.decode('ascii').strip()
                            hashes[relative] = hashlib.sha256(raw).hexdigest()
                        else:
                            inner = raw.decode('ascii')
                    else:
                        hashes[relative] = sha256(data)
        except (OSError, UnicodeError, tarfile.TarError) as error:
            raise PreflightError('Unreadable appliance tarball or metadata.') from error
        check(actual_version == version and inner is not None and REQUIRED <= (set(hashes) | {'SHA256SUMS'}),
              'Package version or required files do not match.')
        expected_inner = {}
        for line in inner.splitlines():
            match = re.fullmatch(r'([a-f0-9]{64}) [ *](?:\./)?(.+)', line)
            check(match and match[2] not in expected_inner, 'Invalid or repeated inner checksum row.')
            expected_inner[match[2]] = match[1]
        check(expected_inner == hashes, 'Inner checksums do not cover and match all appliance files.')
    return {'version': version, 'sha256': expected, 'package_checked': True,
            'entry_count': len(names), 'expanded_bytes': total}


def ip(value):
    check(isinstance(value, str) and '%' not in value, 'Invalid server or DNS address.')
    try:
        return ipaddress.ip_address(value)
    except ValueError as error:
        raise PreflightError('Invalid server or DNS address.') from error


def host_blockers(facts):
    """Evaluate observed facts, without trusting them as durable install authorization."""
    check(isinstance(facts, dict) and set(facts) == FACT_KEYS, 'Incomplete or unexpected host facts.')
    for name in ('dedicated', 'host_key_verified', 'existing_application', 'existing_archive_data'):
        check(type(facts[name]) is bool, f'Invalid {name} fact.')
    for name in ('memory_bytes', 'available_bytes', 'capacity_bytes'):
        check(type(facts[name]) is int and 0 <= facts[name] <= 2 ** 63 - 1,
              f'Invalid {name} fact.')
    check(isinstance(facts['listening_ports'], list) and len(facts['listening_ports']) <= 65535
          and all(type(port) is int and 1 <= port <= 65535 for port in facts['listening_ports']),
          'Invalid listening port facts.')
    check(isinstance(facts['dns_addresses'], list) and len(facts['dns_addresses']) <= 16,
          'Invalid DNS facts.')
    address = ip(facts['public_address'])
    dns = {ip(item) for item in facts['dns_addresses']}
    blockers = []
    if not facts['dedicated'] or facts['existing_application'] or facts['existing_archive_data']:
        blockers.append('Target is not a clean, dedicated VPS.')
    if not facts['host_key_verified']:
        blockers.append('Confirm the SSH host key independently using the provider console.')
    if facts['ubuntu_version'] not in ('24.04', '26.04') or facts['architecture'] != 'x86_64':
        blockers.append('Use Ubuntu 24.04 or 26.04 LTS on x86_64.')
    if facts['memory_bytes'] < 1024 ** 3:
        blockers.append('Target has less than 1 GiB of memory.')
    if facts['capacity_bytes'] < 10 ** 9 or facts['available_bytes'] < facts['capacity_bytes'] + 5 * 1024 ** 3:
        blockers.append('Available storage must cover declared archive capacity plus 5 GiB headroom.')
    if not address.is_global or dns != {address}:
        blockers.append('Customer hostname must resolve only to the verified public VPS address.')
    if set(facts['listening_ports']) & {80, 443}:
        blockers.append('Ports 80/443 are already in use; leave the existing service untouched.')
    return blockers


def report(package, facts):
    blockers = host_blockers(facts)
    return {**package, 'isolated_rehearsal_preflight': 'blocked' if blockers else 'passed',
            'blockers': blockers, 'customer_ready': False,
            'customer_gates': ['Approved customer release and signed Windows installer/update feed',
                               'Trusted public HTTPS and real customer sign-in on the deployed appliance',
                               'Physical Windows acceptance, including interrupted large upload',
                               'Independent recovery from real offsite immutable backup']}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive')
    parser.add_argument('--version', required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--host-facts', required=True, help='JSON observations from independent, read-only preflight')
    args = parser.parse_args(argv)
    try:
        with open(args.host_facts, 'rb') as facts_file:
            raw = facts_file.read(MAX_FACTS + 1)
        check(len(raw) <= MAX_FACTS, 'Host facts exceed size limit.')
        result = report(verify_release(args.archive, args.version, args.sha256), json.loads(raw))
    except (OSError, ValueError) as error:
        print(json.dumps({'isolated_rehearsal_preflight': 'blocked', 'customer_ready': False,
                          'blockers': [str(error)]}, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 2 if result['blockers'] else 0


if __name__ == '__main__':
    sys.exit(main())
