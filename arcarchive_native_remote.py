"""Fixed remote runner. Sent only over a pinned one-time root SSH connection."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT_KEYS = Path('/root/.ssh/authorized_keys')
SUPPORT = 'arcarchive-support'
DATA = Path('/srv/arcarchive')
MAX_SIZE = 2 * 1024 ** 3


def require(condition):
    if not condition:
        raise RuntimeError('Pilot gate refused')


def command(args, **kwargs):
    return subprocess.run(args, check=True, timeout=kwargs.pop('timeout', 60),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, **kwargs)


def consume_root(plan):
    require(ROOT_KEYS.is_file() and not ROOT_KEYS.is_symlink())
    lines = ROOT_KEYS.read_text().splitlines()
    blob = plan['root_public'].split()[1]
    matches = [line for line in lines if blob in line.split()]
    require(matches)
    fd, tmp = tempfile.mkstemp(dir=ROOT_KEYS.parent)
    with os.fdopen(fd, 'w') as out:
        out.write(''.join(line + '\n' for line in lines if line not in matches))
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, ROOT_KEYS)
    parent = os.open(ROOT_KEYS.parent, os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    require(not any(blob in line.split() for line in ROOT_KEYS.read_text().splitlines()))
    print('ROOT_KEY_REMOVED', flush=True)
    require(matches == [plan['root_line']])


def fresh_host(plan):
    require(os.getuid() == 0 and os.uname().machine == 'x86_64')
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines()
                   if '=' in line and not line.startswith('#'))
    require(release.get('ID', '').strip('"') == 'ubuntu'
            and release.get('VERSION_ID', '').strip('"') in ('24.04', '26.04'))
    require(os.environ.get('SSH_CONNECTION', '').split()[0] == plan['management_ip'])
    require(int(time.time()) < plan['expires'])
    require({item[4][0] for item in socket.getaddrinfo(plan['hostname'], 443, type=socket.SOCK_STREAM)}
            == {plan['address']})
    require(not any(Path(path).exists() or Path(path).is_symlink() for path in
                    ('/etc/arcarchive', '/opt/arcarchive', str(DATA), '/etc/vlyntro',
                     '/opt/vlyntro', '/var/lib/docker', '/etc/caddy', '/etc/nginx',
                     '/etc/apache2', '/var/lib/postgresql', '/home/arcarchive-support',
                     '/usr/local/sbin/arcarchive-support-status')))
    require(not any(shutil.which(binary) for binary in ('docker', 'podman', 'caddy', 'nginx', 'apache2', 'arcarchive')))
    require(int(Path('/proc/meminfo').read_text().splitlines()[0].split()[1]) * 1024 >= 1024 ** 3)
    require(shutil.disk_usage('/srv').free >= plan['capacity_gb'] * 10 ** 9 + 5 * 1024 ** 3)
    # Reject all unexpected non-loopback listeners, TCP and UDP, not only 80/443.
    listeners = subprocess.check_output(['ss', '-H', '-lntu'], text=True, timeout=10)
    for line in listeners.splitlines():
        fields = line.split()
        require(len(fields) >= 5)
        host, port = fields[4].rsplit(':', 1)
        host = host.strip('[]').split('%')[0]
        if host in ('*', '0.0.0.0', '::'):
            require(fields[0] == 'tcp' and port == '22')
        else:
            require(ipaddress.ip_address(host).is_loopback or (fields[0] == 'tcp' and port == '22'))


def receive(plan, scratch):
    archive = scratch / 'release.tar.gz'
    require(type(plan['size']) is int and 0 < plan['size'] <= MAX_SIZE)
    remaining = plan['size']
    digest = hashlib.sha256()
    with archive.open('xb') as out:
        while remaining:
            block = sys.stdin.buffer.read(min(remaining, 1024 * 1024))
            require(block)
            out.write(block)
            digest.update(block)
            remaining -= len(block)
    require(not sys.stdin.buffer.read(1) and digest.hexdigest() == plan['sha256'])
    # The controller already verified the full manifest; enforce safe extraction here too.
    root = 'arcarchive-appliance-' + plan['version'] + '-linux-x64'
    total = 0
    seen = set()
    with tarfile.open(archive, 'r:gz') as tar:
        for member in tar:
            parts = member.name.split('/')
            require(parts[0] == root and all(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}', p) for p in parts)
                    and member.name not in seen and len(seen) < 1024)
            seen.add(member.name)
            dest = scratch.joinpath(*parts)
            if member.isdir():
                dest.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                require(member.isreg() and not getattr(member, 'sparse', None))
                total += member.size
                require(total <= 4 * 1024 ** 3)
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with dest.open('xb') as out, tar.extractfile(member) as source:
                    shutil.copyfileobj(source, out)
                dest.chmod(0o700 if member.mode & 0o111 else 0o600)
    return scratch / root


def setup_support(plan):
    # No sudo, Docker membership, unrestricted shell, logs or archive file access.
    # The forced command has no caller-controlled arguments.
    command(['/usr/sbin/useradd', '--system', '--create-home', '--home-dir', '/home/arcarchive-support',
             '--shell', '/bin/sh', SUPPORT])
    home = Path('/home/arcarchive-support')
    os.chown(home, 0, 0)
    home.chmod(0o755)
    ssh = home / '.ssh'
    ssh.mkdir(mode=0o755)
    ssh.chmod(0o755)  # root-owned, but sshd must be able to traverse as the support user
    authorized = ssh / 'authorized_keys'
    authorized.write_text('restrict,from="' + plan['management_ip'] + '/32",command="/usr/local/sbin/arcarchive-support-status" '
                          + plan['support_public'] + ' vlyntro-arcarchive-support\n')
    authorized.chmod(0o644)
    script = Path('/usr/local/sbin/arcarchive-support-status')
    with script.open('x') as out:
        out.write('#!/bin/sh\nset -eu\n[ "$SSH_ORIGINAL_COMMAND" = status ] || exit 1\n'
                  '/usr/bin/systemctl is-active --quiet arcarchive\n'
                  '/usr/bin/systemctl is-active --quiet caddy\nprintf "SUPPORT_OK\\n"\n')
    script.chmod(0o755)
    command(['/usr/sbin/usermod', '--lock', SUPPORT])


def run():
    require(os.getuid() == 0)
    os.umask(0o077)
    raw = sys.stdin.buffer.readline(65537)
    require(len(raw) <= 65536 and raw.endswith(b'\n'))
    plan = json.loads(raw)
    # Remove the exact temporary identity before any installer, including preflight failure.
    # A disconnect before this marker requires provider-console cleanup; no retry.
    consume_root(plan)
    fresh_host(plan)
    with tempfile.TemporaryDirectory(prefix='arcarchive-pilot-', dir='/root') as directory:
        scratch = Path(directory)
        package = receive(plan, scratch)
        fresh_host(plan)
        # Fixed synthetic identity; no customer details, secrets or commands from intake.
        values = {'ARC_HOSTNAME': plan['hostname'], 'ARC_ORG_NAME': 'ArcArchive Synthetic Pilot',
                  'ARC_OWNER_EMAIL': 'owner@example.com', 'ARC_OWNER_NAME': 'Synthetic Owner',
                  'ARC_AUTH': 'local', 'ARC_CAPACITY': str(plan['capacity_gb']) + 'GB',
                  'ARC_DATA_ROOT': str(DATA), 'ARC_TLS': 'acme', 'ACME_EMAIL': plan['acme_email'],
                  'SSH_PORT': '22', 'MANAGEMENT_CIDRS': plan['management_ip'] + '/32',
                  'ARC_SYNTHETIC_PROJECTS': '0'}
        require(all(re.fullmatch(r'[A-Za-z0-9@._+% /-]+', value) for value in values.values()))
        env = scratch / 'appliance.env'
        env.write_text(''.join(key + '=' + value + '\n' for key, value in values.items()))
        env.chmod(0o600)
        # One fixed vendor invocation, no --force or automatic retry. No installer logs leave the host.
        # No OS full-upgrade/reboot; the vendor package phase installs its required dependencies.
        log = Path('/root/arcarchive-pilot-install.log')
        with log.open('xb') as out:
            subprocess.run(['/bin/bash', str(package / 'install.sh'), '--env', str(env)],
                           cwd=package, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                           check=True, timeout=2100)
        setup_support(plan)
        require(shutil.disk_usage(DATA).free >= plan['capacity_gb'] * 10 ** 9 + 5 * 1024 ** 3)
        config = json.loads(Path('/etc/arcarchive/appliance.json').read_text())
        appliance_id = config['applianceId']
        require(isinstance(appliance_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', appliance_id))
        print('APPLIANCE_ID ' + appliance_id, flush=True)
        print('CAPACITY_OK', flush=True)
        print('INSTALLER_VERIFIED', flush=True)


if __name__ == '__main__':
    try:
        run()
    except Exception:
        # Local log and provider console are the recovery path; never emit secrets or arbitrary errors.
        print('NEEDS_REVIEW', flush=True)
        sys.exit(1)
