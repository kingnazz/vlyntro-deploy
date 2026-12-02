"""Provider-agnostic VPS onboarding without manual SSH sessions.

1. Register the server and start onboarding: Deploy generates a one-time
   Ed25519 bootstrap key. Paste its public half into the provider's SSH key
   field when ordering the VPS (supported by SSD Nodes and most providers),
   so no root password is ever typed into Deploy.
2. Enter the VPS address. Deploy scans the host keys; the operator confirms
   the fingerprint against the provider console. It is pinned from then on.
3. Approve the bootstrap with typed confirmation. The controller connects
   once with strict host-key checking, runs the fixed script below (Docker,
   a locked agent account, the agent itself, a root-owned policy, the
   managed proxy, firewall and SSH hardening), the agent enrolls with a
   one-time code, and the script removes the bootstrap key. The controller
   then erases its private half.

Provider APIs plug in through ``Provider``; the manual path works anywhere.
"""
import base64
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import fleet
import lifecycle
import protocol
import vault
from control import ControlError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

AGENT_FILES = ('agent.py', 'backup_agent.py', 'collect_host.py', 'control.py', 'instances.py', 'package.py', 'protocol.py', 'recovery.py',
               'relay.py', 'resources.py', 'runtime.py', 'vault.py')
STEPS = ('packages', 'docker', 'accounts', 'proxy', 'agent', 'service', 'firewall', 'ssh', 'hostkeys')
# hostkeys runs only for servers bought through a provider: their first host key travelled in cloud-init user data,
# which the provider's metadata service keeps readable on the server, so the bootstrap replaces it at the end.
DEFAULT_STEPS = STEPS[:-1]
FINGERPRINT = re.compile(r'SHA256:[A-Za-z0-9+/]{43}')
ADDRESS = re.compile(r'[0-9a-fA-F:.]{3,45}')
ROOT = Path(__file__).resolve().parent
CADDY_IMAGE = 'caddy:2.10-alpine@sha256:0000000000000000000000000000000000000000000000000000000000000000'


class Provider:
    """Interface for provider API automation (create a server with the bootstrap key attached)."""

    name = 'manual'

    def create(self, label, region, plan, public_key):  # pragma: no cover - adapters implement this
        raise ControlError('This provider has no API adapter yet; create the VPS in its console')


def now():
    return int(time.time())


def keypair(label):
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return private, f'{public} vlyntro-deploy-bootstrap-{label}'


def fingerprint(line):
    """OpenSSH-style SHA256 fingerprint of a known_hosts or keyscan line."""
    parts = line.split()
    blob = base64.b64decode(parts[-1] if len(parts) == 2 else parts[2])
    return 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')


def bundle():
    """The agent ships from the controller's own code, so both sides always run one version."""
    buffer = io.BytesIO()
    # mtime=0 in the gzip header too: 'w:gz' stamps the current time, so the checksum changed every second.
    with gzip.GzipFile(fileobj=buffer, mode='wb', mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode='w', format=tarfile.PAX_FORMAT) as archive:
        for name in AGENT_FILES:
            data = (ROOT / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            archive.addfile(info, io.BytesIO(data))
    raw = buffer.getvalue()
    return base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest()


def policy_for(server, settings):
    root = settings['root']
    backup = {'backup': settings['backup']} if settings.get('backup') else {}
    return {**backup, 'server': server, 'operations': True, 'shared_networks': ['vlyntro-proxy'], 'projects': {},
            'packages': {'root': f'{root}/projects', 'prefixes': ['demo-', 'crm-', 'dev-', 'site-', 'app-'],
                         'registries': settings['registries'],
                         'actions': ['provision', 'route', 'suspend', 'resume', 'job', 'go-live', 'teardown',
                                     'transfer-out', 'transfer-in', 'dns-check', 'resources', 'logs',
                                     'backup-offsite', 'restore-test', 'restore-offsite', 'configure', 'upgrade', 'health-check'],
                         'caddy': {'container': 'vlyntro-caddy', 'sites': f'{root}/caddy/sites'},
                         'archive_image': settings['archive_image'], 'max_projects': settings['max_projects']}}


def script(server, code, settings, controller_fingerprint, controller_url, steps=STEPS):
    """Render the fixed bootstrap. Every interpolated value is validated and shell-quoted."""
    if not protocol.AGENT_ID.fullmatch(server) or set(steps) - set(STEPS):
        raise ControlError('Invalid bootstrap parameters')
    encoded, digest = bundle()
    policy = json.dumps(policy_for(server, settings), indent=1)
    root = settings['root']
    # Every real server publishes 80 and 443. An isolated test server reached over the Docker network publishes
    # nothing (rootless CI cannot bind ports below 1024); only the API sets this, never the settings form.
    ports = '' if settings.get('publish') == 'none' else '    ports: ["80:80", "443:443", "443:443/udp"]\n'
    caddy_compose = (f'name: vlyntro-caddy\nservices:\n  caddy:\n    image: "{settings["caddy_image"]}"\n'
                     '    container_name: vlyntro-caddy\n    restart: unless-stopped\n'
                     + ports +
                     f'    volumes: ["./Caddyfile:/etc/caddy/Caddyfile:ro", "{root}/caddy/sites:/etc/caddy/sites:ro", '
                     '"data:/data", "config:/config"]\n'
                     '    cap_drop: [ALL]\n    cap_add: [NET_BIND_SERVICE]\n    security_opt: ["no-new-privileges:true"]\n'
                     'volumes: {data: {}, config: {}}\n')
    # Internal TLS (a local CA) is for staging and isolated test servers that cannot complete public ACME.
    if settings.get('tls') != 'internal' and not re.fullmatch(r'[A-Za-z0-9._%+-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}', settings['acme_email']):
        raise ControlError('The certificate email setting is not a plain address')
    tls = '\tlocal_certs\n\tskip_install_trust\n' if settings.get('tls') == 'internal' else f'\temail {settings["acme_email"]}\n'
    caddyfile = '{\n' + tls + '}\nimport /etc/caddy/sites/*.caddy\n'
    unit = ('[Unit]\nDescription=Vlyntro Deploy agent\nAfter=docker.service network-online.target\nRequires=docker.service\n\n'
            '[Service]\nUser=vlyntro-agent\nGroup=vlyntro-agent\nSupplementaryGroups=docker\nEnvironmentFile=-/etc/vlyntro/agent.env\n'
            f'ExecStart=/usr/bin/python3 /opt/vlyntro/agent/agent.py run --state /var/lib/vlyntro-agent '
            f'--policy /etc/vlyntro/agent-policy.json --controller {controller_url}\n'
            'NoNewPrivileges=yes\nProtectHome=yes\nPrivateTmp=yes\nUMask=0077\nMemoryMax=192M\nCPUQuota=40%\n'
            'Restart=always\nRestartSec=5\n\n[Install]\nWantedBy=multi-user.target\n')
    quoted = {key: shlex.quote(value) for key, value in {
        'SERVER': server, 'CODE': code, 'FINGERPRINT': controller_fingerprint, 'CONTROLLER': controller_url,
        'BUNDLE': encoded, 'BUNDLE_SHA256': digest, 'POLICY': policy, 'CADDY_COMPOSE': caddy_compose,
        'CADDYFILE': caddyfile, 'UNIT': unit, 'ROOT': root, 'STEPS': ' '.join(steps),
        'MARKER': f'vlyntro-deploy-bootstrap-{server}', 'AGENT_ENV': settings.get('agent_env', '')}.items()}
    header = ''.join(f'{key}={value}\n' for key, value in quoted.items())
    return '#!/usr/bin/env bash\nset -euo pipefail\numask 027\n' + header + BOOTSTRAP


# Removes the provider-installed bootstrap key and reports it only once the file no longer contains it. Runs first,
# before any other step, so a session that stops part-way has still removed the key.
REMOVE_KEY = r'''
remove_key() {
  local keys=/root/.ssh/authorized_keys
  if [ -f "$keys" ] && grep -qF -- "$MARKER" "$keys"; then
    grep -vF -- "$MARKER" "$keys" > "$keys.new" || true
    chmod 0600 "$keys.new" && mv "$keys.new" "$keys"
  fi
  if [ ! -f "$keys" ] || ! grep -qF -- "$MARKER" "$keys"; then echo VLYNTRO-KEY-REMOVED; fi
}
remove_key
'''

BOOTSTRAP = REMOVE_KEY + r'''
has() { [[ " $STEPS " == *" $1 "* ]]; }
step() { echo "VLYNTRO-STEP $1"; }
if has packages; then
  step packages
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -yq python3 python3-cryptography ca-certificates curl gnupg ufw unattended-upgrades
fi
if has docker && ! command -v docker >/dev/null; then
  step docker
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-compose-plugin
  systemctl enable --now docker
fi
if has accounts; then
  step accounts
  getent group docker >/dev/null || groupadd --system docker
  id vlyntro-agent >/dev/null 2>&1 || useradd --system --home-dir /var/lib/vlyntro-agent --shell /usr/sbin/nologin vlyntro-agent
  usermod -aG docker vlyntro-agent
  install -d -m 0700 -o vlyntro-agent -g vlyntro-agent /var/lib/vlyntro-agent
  install -d -m 0755 -o vlyntro-agent -g vlyntro-agent "$ROOT" "$ROOT/projects" "$ROOT/caddy" "$ROOT/caddy/sites"
fi
if has proxy; then
  step proxy
  printf '%s' "$CADDYFILE" > "$ROOT/caddy/Caddyfile"
  printf '%s' "$CADDY_COMPOSE" > "$ROOT/caddy/compose.yaml"
  chmod 0644 "$ROOT/caddy/Caddyfile" "$ROOT/caddy/compose.yaml"
  docker compose --project-directory "$ROOT/caddy" -f "$ROOT/caddy/compose.yaml" up -d --wait
fi
if has agent; then
  step agent
  install -d -m 0755 /opt/vlyntro /opt/vlyntro/agent /etc/vlyntro
  printf '%s' "$BUNDLE" | base64 -d > /tmp/vlyntro-agent.tgz
  echo "$BUNDLE_SHA256  /tmp/vlyntro-agent.tgz" | sha256sum -c - >/dev/null
  tar -xzf /tmp/vlyntro-agent.tgz -C /opt/vlyntro/agent && rm -f /tmp/vlyntro-agent.tgz
  # Root-owned and read-only for the agent account, whatever umask the extraction used.
  chown -R root:root /opt/vlyntro/agent && chmod -R a+rX,go-w /opt/vlyntro/agent
  printf '%s\n' "$POLICY" > /etc/vlyntro/agent-policy.json
  chown root:root /etc/vlyntro/agent-policy.json && chmod 0644 /etc/vlyntro/agent-policy.json
  if [ -n "$AGENT_ENV" ]; then
    printf '%s\n' "$AGENT_ENV" > /etc/vlyntro/agent.env
    chown root:vlyntro-agent /etc/vlyntro/agent.env && chmod 0640 /etc/vlyntro/agent.env
  fi
  set -a; [ -f /etc/vlyntro/agent.env ] && . /etc/vlyntro/agent.env; set +a
  # Values travel in the environment (su -m) and are only ever expanded as quoted "$VAR" words.
  export VLYNTRO_ENROLLMENT_CODE="$CODE" CONTROLLER SERVER FINGERPRINT
  su -m -s /bin/sh vlyntro-agent -c 'cd /var/lib/vlyntro-agent && exec python3 /opt/vlyntro/agent/agent.py enroll \
    --state /var/lib/vlyntro-agent --policy /etc/vlyntro/agent-policy.json \
    --controller "$CONTROLLER" --server "$SERVER" --controller-fingerprint "$FINGERPRINT"'
  unset VLYNTRO_ENROLLMENT_CODE
fi
if has service; then
  step service
  printf '%s' "$UNIT" > /etc/systemd/system/vlyntro-agent.service
  systemctl daemon-reload
  systemctl enable --now vlyntro-agent
fi
if has firewall; then
  step firewall
  ufw default deny incoming
  ufw default allow outgoing
  for rule in 22/tcp 80/tcp 443/tcp 443/udp; do ufw allow "$rule"; done
  ufw --force enable
fi
if has ssh; then
  step ssh
  sshd=$(command -v sshd || echo /usr/sbin/sshd)
  if [ ! -d /etc/ssh/sshd_config.d ] || ! grep -qiE '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/' /etc/ssh/sshd_config; then
    echo "sshd does not read /etc/ssh/sshd_config.d; harden SSH from the provider console" >&2; exit 1
  fi
  # sshd keeps the first value it reads and reads drop-ins in name order: 00- wins over a provider's
  # 50-cloud-init.conf. The old 60- file lost to such files and is removed.
  rm -f /etc/ssh/sshd_config.d/60-vlyntro.conf
  printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' > /etc/ssh/sshd_config.d/00-vlyntro.conf
  chmod 0644 /etc/ssh/sshd_config.d/00-vlyntro.conf
  "$sshd" -t
  if command -v systemctl >/dev/null; then systemctl reload ssh 2>/dev/null || systemctl reload sshd; fi
  # Verify what sshd actually applies, for root and for any other account, including Match blocks.
  for spec in user=root,host=vlyntro-check,addr=192.0.2.10 user=vlyntro-check,host=vlyntro-check,addr=198.51.100.10; do
    effective=$("$sshd" -T -C "$spec")
    grep -qx 'passwordauthentication no' <<< "$effective" || { echo "SSH still accepts passwords ($spec)" >&2; exit 1; }
    grep -qxE '(kbdinteractiveauthentication|challengeresponseauthentication) no' <<< "$effective" \
      || { echo "SSH still accepts keyboard-interactive logins ($spec)" >&2; exit 1; }
    grep -qxE 'permitrootlogin (prohibit-password|without-password|no)' <<< "$effective" \
      || { echo "SSH still allows root password logins ($spec)" >&2; exit 1; }
  done
  echo VLYNTRO-SSH-VERIFIED
fi
if has hostkeys; then
  step hostkeys
  rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub
  ssh-keygen -A
  if command -v systemctl >/dev/null; then systemctl reload ssh 2>/dev/null || systemctl reload sshd; fi
  echo VLYNTRO-HOSTKEYS-REPLACED
fi
echo VLYNTRO-BOOTSTRAP-OK
'''


def settings(executor):
    with executor.store.connection() as db:
        row = db.execute("SELECT value FROM settings WHERE key='onboarding'").fetchone()
    saved = json.loads(row[0]) if row else {}
    return {'root': '/srv/vlyntro', 'registries': ['ghcr.io/kingnazz/'], 'archive_image': lifecycle_default_archive(),
            'caddy_image': CADDY_IMAGE, 'max_projects': 25, 'acme_email': 'ops@vlyntro.com',
            'controller_url': 'https://agents.vlyntro.com', 'steps': list(DEFAULT_STEPS), **saved}


def lifecycle_default_archive():
    return 'busybox:1.37@sha256:0000000000000000000000000000000000000000000000000000000000000000'


def row(executor, server):
    with executor.store.connection() as db:
        found = db.execute('SELECT * FROM onboarding WHERE server=?', (server,)).fetchone()
    if found is None:
        raise ControlError('Start onboarding for this server first')
    data = dict(found)
    data['steps'] = json.loads(data['steps'])
    return data


def compose_host(executor, server):
    registered = next((item for item in executor.fleet.servers() if item['host'] == server), None)
    if registered is None:
        raise ControlError('Register the server before onboarding it.')
    if registered.get('attachment_mode', fleet.COMPOSE_ATTACHMENT) != fleet.COMPOSE_ATTACHMENT:
        raise ControlError('Standard Deploy onboarding cannot run on a native ArcArchive attachment.')
    return registered


def begin(executor, actor, request):
    server = lifecycle.text(request, 'server', 63)
    registered = compose_host(executor, server)
    if registered['status'] == 'enrolled':
        raise ControlError('Onboard a registered server that has not enrolled yet')
    with executor.store.connection() as db:
        previous = db.execute('SELECT status FROM onboarding WHERE server=?', (server,)).fetchone()
    if previous and previous['status'] == 'cleanup required':
        raise ControlError('The last bootstrap key may still be authorized on this server. Remove it first.')
    private, public = keypair(server)
    sealed = base64.b64encode(vault.seal_bytes(private.encode(), [executor.fleet.identity.box_public],
                                               {'onboarding': server})).decode()
    with executor.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO onboarding VALUES (?, 'ssh-key', ?, ?, '', 'awaiting server', '[]', ?, ?)",
                   (server, public, sealed, now(), now()))
        lifecycle.audit(executor, db, actor, server, server, 'onboarding', 'bootstrap key issued', public.split()[1][:16] + '…')
    return {'server': server, 'public_key': public}


def scan(executor, actor, request):
    server = lifecycle.text(request, 'server', 63)
    registered = compose_host(executor, server)
    record = row(executor, server)
    address, port = registered.get('address', ''), int(lifecycle.text(request, 'port', 5) or 22)
    if not ADDRESS.fullmatch(address or '') or not 1 <= port <= 65535:
        raise ControlError('Record the server’s public IP address first')
    output = subprocess.run(['ssh-keyscan', '-T', '10', '-p', str(port), '-t', 'ed25519,ecdsa,rsa', address],
                            capture_output=True, text=True, timeout=30).stdout
    keys = [line for line in output.splitlines() if line and not line.startswith('#')]
    if not keys:
        raise ControlError('The server did not answer on SSH yet. Try again once it has booted.')
    candidates = {fingerprint(line): line for line in keys}
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE onboarding SET steps=?, status='confirm host key', updated=? WHERE server=?",
                   (json.dumps([{'candidates': candidates, 'port': port}]), now(), server))
    return {'fingerprints': sorted(candidates), 'port': port}


def trust(executor, actor, request):
    server = lifecycle.text(request, 'server', 63)
    compose_host(executor, server)
    record = row(executor, server)
    chosen = lifecycle.text(request, 'fingerprint', 60)
    candidates = (record['steps'] or [{}])[0].get('candidates', {})
    if not FINGERPRINT.fullmatch(chosen) or chosen not in candidates:
        raise ControlError('Confirm one of the scanned fingerprints exactly as the provider console shows it')
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE onboarding SET host_key=?, status='ready to bootstrap', updated=? WHERE server=?",
                   (json.dumps({'line': candidates[chosen], 'fingerprint': chosen, 'port': record['steps'][0]['port']}),
                    now(), server))
        lifecycle.audit(executor, db, actor, server, server, 'onboarding', 'host key pinned', chosen)
    return chosen


def check(executor, server, project):
    if server != 'controller':
        raise ControlError('Bootstrap runs on the controller')
    compose_host(executor, project)
    record = row(executor, project)
    if not record['private_key']:
        raise ControlError('The bootstrap key was already used. Start onboarding again to issue a new one.')
    if record['status'] != 'ready to bootstrap' or not record['host_key']:
        raise ControlError('Pin the server’s host key before bootstrapping')


def ssh_session(executor, server, record, text, timeout=1800):
    """Run one script as root over SSH with the stored bootstrap key and the pinned host key.

    Returns (stdout, stderr, finished). Output written before a timeout is kept: it says which steps ran and
    whether the key was already removed.
    """
    registered = compose_host(executor, server)
    pinned = json.loads(record['host_key'])
    private, _ = vault.open_bytes(base64.b64decode(record['private_key']), executor.fleet.identity.box,
                                  context={'onboarding': server})
    with tempfile.TemporaryDirectory() as scratch:
        key, known = Path(scratch, 'key'), Path(scratch, 'known_hosts')
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(private)
        host = registered['address']
        line = pinned['line'].split(None, 1)[1]
        known.write_text(f'[{host}]:{pinned["port"]} {line}\n' if pinned['port'] != 22 else f'{host} {line}\n')
        command = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={known}',
                   '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15',
                   '-i', str(key), '-p', str(pinned['port']), f'root@{host}', 'bash -s']
        try:
            result = subprocess.run(command, input=text, capture_output=True, text=True, timeout=timeout)
            return result.stdout, result.stderr, result.returncode == 0
        except subprocess.TimeoutExpired as error:
            partial = error.stdout.decode(errors='replace') if isinstance(error.stdout, bytes) else (error.stdout or '')
            return partial, f'The SSH session did not finish within {timeout // 60} minutes', False
        except OSError:
            return '', 'The SSH client could not run', False


def settle_key(executor, db, actor, server, removed, status, detail):
    """Erase the stored bootstrap key only once the server confirmed it no longer accepts it.

    Otherwise the key stays sealed on the controller and onboarding waits in 'cleanup required': it can still be
    used to remove itself, or the operator confirms they removed it from the provider console.
    """
    if removed:
        db.execute("UPDATE onboarding SET private_key='', status=?, updated=? WHERE server=?", (status, now(), server))
    else:
        db.execute("UPDATE onboarding SET status='cleanup required', updated=? WHERE server=?", (now(), server))
    lifecycle.audit(executor, db, actor, server, server, 'onboarding', status if removed else 'cleanup required',
                    detail + ('; bootstrap key removed from the server and destroyed' if removed
                              else '; the server did not confirm removing the bootstrap key, so the controller keeps it'))


def bootstrap(executor, job):
    """Controller-side job: one SSH session with the pinned host key. The key is destroyed once the server removed it."""
    server = job['project']
    record = row(executor, server)
    config = settings(executor)
    import backups
    if backups.configured(executor):
        config = {**config, 'backup': backups.agent_section(executor)}  # Written into the root-owned policy.
    code = executor.fleet.issue_code(job['actor'], server)
    steps = [step for step in config['steps'] if step != 'hostkeys'] + (['hostkeys'] if record['method'] == 'provider' else [])
    text = script(server, code['code'], config, code['controller_fingerprint'], config['controller_url'], steps)
    stdout, stderr, finished = ssh_session(executor, server, record, text)
    steps = [line.split()[1] for line in stdout.splitlines() if line.startswith('VLYNTRO-STEP ')]
    removed = 'VLYNTRO-KEY-REMOVED' in stdout.splitlines()
    verified = 'ssh' not in steps or 'VLYNTRO-SSH-VERIFIED' in stdout.splitlines()
    replaced = 'hostkeys' not in steps or 'VLYNTRO-HOSTKEYS-REPLACED' in stdout.splitlines()
    ok = finished and removed and verified and replaced and 'VLYNTRO-BOOTSTRAP-OK' in stdout.splitlines()
    with executor.store.connection(write=True) as db:
        db.execute('UPDATE onboarding SET steps=?, updated=? WHERE server=?', (json.dumps([{'completed': steps}]), now(), server))
        settle_key(executor, db, job['actor'], server, removed, 'bootstrapped' if ok else 'bootstrap failed', ', '.join(steps))
    if not ok:
        tail = ' / '.join((stderr or stdout).strip().splitlines()[-3:])[:300]
        if finished and not verified:
            tail = 'SSH hardening could not be verified. ' + tail
        advice = '' if removed else (' The bootstrap key may still be authorized on the server: use Remove bootstrap key, '
                                     'or remove it in the provider console and confirm that here.')
        raise ControlError('Bootstrap stopped after ' + (steps[-1] if steps else 'connecting') + ': ' + tail + advice)
    return {'steps': steps, 'detail': 'Bootstrap complete: ' + ', '.join(steps) + '. Bootstrap key removed and SSH hardening verified.'}


def cleanup_script(server):
    return f'#!/usr/bin/env bash\nset -euo pipefail\nMARKER={shlex.quote(f"vlyntro-deploy-bootstrap-{server}")}\n' + REMOVE_KEY


def check_cleanup(executor, server, project):
    if server != 'controller':
        raise ControlError('Key removal runs on the controller')
    compose_host(executor, project)
    record = row(executor, project)
    if record['status'] != 'cleanup required' or not record['private_key'] or not record['host_key']:
        raise ControlError('There is no bootstrap key waiting to be removed from this server')


def cleanup(executor, job):
    """Controller-side job after an interrupted bootstrap: connect once more, only to remove the bootstrap key."""
    server = job['project']
    record = row(executor, server)
    stdout, stderr, finished = ssh_session(executor, server, record, cleanup_script(server), timeout=120)
    removed = finished and 'VLYNTRO-KEY-REMOVED' in stdout.splitlines()
    with executor.store.connection(write=True) as db:
        settle_key(executor, db, job['actor'], server, removed, 'bootstrap failed', 'cleanup after an interrupted bootstrap')
    if not removed:
        raise ControlError('The server did not confirm removing the bootstrap key: '
                           + ' / '.join((stderr or stdout).strip().splitlines()[-2:])[:200]
                           + '. Remove it in the provider console, then confirm that here.')
    return {'detail': 'Bootstrap key removed from the server and destroyed. Create a new key to bootstrap again.'}


def discard(executor, actor, request):
    """The operator removed the key through the provider console (or rebuilt the server): destroy the stored copy."""
    server = lifecycle.text(request, 'server', 63)
    record = row(executor, server)
    if record['status'] != 'cleanup required':
        raise ControlError('There is no bootstrap key waiting to be removed from this server')
    phrase = f'KEY REMOVED {server}'
    if str(request.get('confirmation', '')).strip() != phrase:
        raise ControlError(f'Type {phrase} once the key is gone from /root/.ssh/authorized_keys on the server')
    with executor.store.connection(write=True) as db:
        db.execute("UPDATE onboarding SET private_key='', status='bootstrap failed', updated=? WHERE server=?", (now(), server))
        lifecycle.audit(executor, db, actor, server, server, 'onboarding', 'bootstrap key discarded',
                        'The operator confirmed removing it through the provider console')
    return {'server': server}


def onboarding_view(executor, actor, operator, request):
    with executor.store.connection() as db:
        rows = [dict(item) for item in db.execute('SELECT server, method, public_key, host_key, status, steps, updated FROM onboarding')]
    for item in rows:
        item['steps'] = json.loads(item['steps'])
        item['host_key'] = json.loads(item['host_key']).get('fingerprint') if item['host_key'] else ''
        candidates = (item['steps'] or [{}])[0].get('candidates')
        if candidates:
            item['candidates'] = sorted(candidates)
        if not operator:
            item.pop('public_key')
    return {'onboarding': rows, 'settings': {key: value for key, value in settings(executor).items() if key != 'agent_env'},
            'controller_fingerprint': executor.fleet.fingerprint}


def save_settings(executor, actor, request):
    current = settings(executor)
    update = {}
    tls = lifecycle.text(request, 'tls', 10)
    if tls:
        if tls not in ('acme', 'internal'):
            raise ControlError('TLS must be acme or internal')
        update['tls'] = tls
    publish = lifecycle.text(request, 'publish', 10)
    if publish:
        if publish not in ('ports', 'none'):
            raise ControlError('Publish must be ports or none')
        update['publish'] = publish
    for key in ('root', 'archive_image', 'caddy_image', 'acme_email', 'controller_url'):
        value = lifecycle.text(request, key, 300)
        if value:
            update[key] = value
    if 'root' in update and not re.fullmatch(r'/[a-z0-9/_-]{2,60}', update['root']):
        raise ControlError('Choose an absolute directory such as /srv/vlyntro')
    for key in ('archive_image', 'caddy_image'):
        if key in update and not re.fullmatch(r'[a-z0-9./:_-]+@sha256:[a-f0-9]{64}', update[key]):
            raise ControlError('Images must be pinned by digest')
    if 'controller_url' in update and not re.fullmatch(r'https://[a-z0-9.-]+|unix:/[A-Za-z0-9/._-]+', update['controller_url']):
        raise ControlError('Use the agents hostname, e.g. https://agents.vlyntro.com')
    # The email is written into the proxy configuration of every server, so it is held to a plain address.
    if 'acme_email' in update and not re.fullmatch(r'[A-Za-z0-9._%+-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}', update['acme_email']):
        raise ControlError('Enter a plain email address for certificate notices')
    registries = lifecycle.text(request, 'registries', 300)
    if registries:
        update['registries'] = [item.strip() for item in registries.split(',') if item.strip()]
        if not all(re.fullmatch(r'[a-z0-9.-]+(?::[0-9]{1,5})?/[a-z0-9./_-]*', item) for item in update['registries']):
            raise ControlError('Registries are image prefixes such as ghcr.io/kingnazz/')
    steps = request.get('steps')
    if isinstance(steps, str) and steps:
        update['steps'] = [item for item in steps.split() if item in DEFAULT_STEPS]
    with executor.store.connection(write=True) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('onboarding', ?)", (json.dumps({**current, **update}),))
        lifecycle.audit(executor, db, actor, 'controller', 'onboarding', 'setting', 'updated', ', '.join(sorted(update)))
    return sorted(update)


def install(executor, state_dir):
    executor.views['onboarding'] = onboarding_view
    executor.operator_routes.update({'onboard-begin': begin, 'onboard-scan': scan, 'onboard-trust': trust,
                                     'onboard-settings': save_settings, 'onboard-discard': discard})
    executor.job_actions['bootstrap'] = {'controller': bootstrap, 'check': check}
    executor.job_actions['bootstrap-cleanup'] = {'controller': cleanup, 'check': check_cleanup}
    original = executor.remote_actions

    def remote_actions(server, project):
        actions = original(server, project)
        return actions + ['bootstrap', 'bootstrap-cleanup'] if server == 'controller' else actions
    executor.remote_actions = remote_actions
