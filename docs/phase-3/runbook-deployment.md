# Deployment runbook: Vlyntro Deploy on vlyntro-core-01

Nothing in this runbook has been run against a real server. Each section ends
with a check; stop at any failed check. Steps marked **approval** need the
owner's explicit go-ahead before they are performed.

## 0. Prerequisites

- The SSD Nodes VPS (Seattle, 4 vCPU, 16 GB, 320 GB, Ubuntu 26.04) is running,
  with the address and root SSH key from the order.
- PR #2 and this PR are reviewed and merged; CI has built the Deploy image and
  recorded its digest (`ghcr.io/kingnazz/vlyntro-deploy@sha256:…`).
- An offline recovery keypair exists. Generate it on the Mac Studio:
  `python3 -c "import vault; print(vault.generate_recovery_key())"` from a
  checkout, store the private half in the password manager, keep the public
  half for step 5.

## 1. Cloudflare (approval)

1. Keep the existing **deploy.vlyntro.com** Access application (individual
   emails, independent MFA, one-hour session).
2. Create a second self-hosted application, **agents.vlyntro.com**, with a
   single **Service Auth** policy. Create one service token per server and one
   for Vlyntro CRM. Record each client ID and the application AUD.
3. Add both hostnames to the tunnel: `deploy.vlyntro.com → http://dashboard:8080`
   and `agents.vlyntro.com → http://gateway:8081`, each with **Protect with
   Access** and the matching AUD, and a final `http_status:404` rule.
4. Demo hostnames: add a **DNS-only** wildcard `*.demo.vlyntro.com` A record
   pointing to vlyntro-core-01. (Cloudflare's universal certificate does not
   cover two-level wildcards, so Caddy on the server issues the certificates.)

Check: anonymous requests to both hostnames are redirected or refused.

## 2. First boot of vlyntro-core-01 (approval)

Over the provider console or the order's SSH key, as root:

```sh
apt-get update && apt-get install -y docker.io docker-compose-v2 python3 python3-cryptography
# The controller image runs as UID 10001. Its socket inherits the host agent's docker group.
printf '%s\n' 'd /run/vlyntro-deploy 2750 10001 docker -' > /etc/tmpfiles.d/vlyntro-deploy.conf
systemd-tmpfiles --create /etc/tmpfiles.d/vlyntro-deploy.conf
```

Create `/etc/vlyntro-deploy/fleet.env` (mode 0600) with `DEPLOY_IMAGE`,
`ACCESS_TEAM`, `ACCESS_AUDIENCE`, `AGENTS_ACCESS_AUDIENCE`,
`AGENT_SERVICE_TOKENS`, `ACCESS_OPERATORS`, `ACCESS_VIEWERS`,
`ACCESS_CSRF_SECRET` (`openssl rand -hex 32`), `TUNNEL_TOKEN_FILE` and
`AGENT_SOCKET_DIR=/run/vlyntro-deploy`, then:

```sh
docker compose --env-file /etc/vlyntro-deploy/fleet.env -f compose.fleet.yaml config --quiet
docker compose --env-file /etc/vlyntro-deploy/fleet.env -f compose.fleet.yaml --profile tunnel up -d
```

Check: `https://deploy.vlyntro.com` shows "Connect your first server" after
MFA, and no container publishes a port (`docker ps --format '{{.Ports}}'`).

## 3. Onboard vlyntro-core-01 to itself through the dashboard

The host agent is installed the same way as any customer server, so no
further shell work is needed:

1. **Servers → Register a server**: ID `vlyntro-core-01`, provider SSD Nodes,
   location Seattle, environment Production, its public address.
2. **Create bootstrap key**, add the public key to `/root/.ssh/authorized_keys`
   (the one manual paste; on later servers it goes into the order form).
3. **Settings → Server onboarding**: agent connection
   `unix:/run/vlyntro-deploy/agent.sock` for this host only, registries
   `ghcr.io/kingnazz/`, digest-pinned Caddy and BusyBox images, certificate email.
4. **Fetch host key**, compare with
   `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the console,
   **It matches**, then **Review bootstrap** and type the confirmation.

Check: the server shows Online with CPU, memory and disk. The onboarding panel reports that the bootstrap
key was removed and SSH hardening verified.

How the bootstrap protects the key and SSH:

- **Key first.** The bootstrap removes its own key from `/root/.ssh/authorized_keys` before any other step.
  The controller destroys its copy only once the server reported the key gone.
- **Hardening that wins.** SSH hardening goes into `sshd_config.d/00-vlyntro.conf`, which takes precedence
  over provider files such as `50-cloud-init.conf`.
- **Verified as applied.** The bootstrap fails unless `sshd -T` reports password and keyboard-interactive
  logins off and root limited to keys.

If a bootstrap stops before the server confirmed removing the key, the panel shows **Remove the bootstrap
key**:

- **Review key removal** connects once more, only to remove it.
- If SSH no longer answers, delete the line ending in `vlyntro-deploy-bootstrap-<server>` from
  `/root/.ssh/authorized_keys` in the provider console, or rebuild the server. Then type the confirmation shown.

A new bootstrap key cannot be issued until one of these is done.

For every later server, set the agent connection back to
`https://agents.vlyntro.com` and add that server's service token to its
`/etc/vlyntro/agent.env` through the onboarding settings.

## 4. Templates and CRM events

1. **Settings → CRM templates**: paste each CRM's published manifest
   (for example `vlyntro-crm` with real digests).
2. Write a random secret to the controller's `crm-webhook-secret` file in the
   `controller-state` volume and configure Vlyntro CRM to sign events with it
   ([contract](package-contract.md#vlyntro-crm-sales-events)).
3. **Settings → Demos**: demo domain `demo.vlyntro.com`, default length.

Check: create a demo for a test customer; it opens behind the access gate,
signs in with the revealed login, and cannot reach the internet.

## 5. Recovery key and backups

Save the offline recovery public key so every transfer and every backup
repository password is also sealed to it (the `recovery-key` setting). Then
install the backup server on the Synology and connect it, following the
[Synology runbook](../phase-4/runbook-synology.md). Store Deploy's own backup
credentials in the password manager (**Backups → Show recovery credentials**).

## Rollback

Stop the stack (`docker compose -f compose.fleet.yaml down`), remove the
tunnel routes for both hostnames, and disable the agent
(`systemctl disable --now vlyntro-agent`). Customer workloads keep running;
they do not depend on Deploy being up. The existing vlyntro-dev deployment is
untouched by every step above.
