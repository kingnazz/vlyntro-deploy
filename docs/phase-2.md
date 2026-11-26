# Phase 2 deployment and recovery

## Cloudflare Access activation

The vlyntro-dev deployment is live at `https://deploy.vlyntro.com` in
read-only mode. The owner is the sole approved Access identity. The Access
application requires an authenticator app or security key and uses a one-hour
session. The dedicated tunnel validates the application JWT before forwarding,
and the origin checks the same assertion independently. Neither container
publishes a port. The original SSH-only preview stays available.

The rollout verified the public Access redirect, the MFA enrollment gate,
anonymous origin denial, a healthy connector, and the original workload IDs.
The authorized owner completes first-time MFA enrollment in their browser.

For a new Cloudflare account, complete Zero Trust activation first. Cloudflare
may require a billing method and authorization for usage beyond free limits.

After activation, use this order:

1. In Cloudflare Zero Trust, create a **Self-hosted** Access application covering
   all paths on `deploy.vlyntro.com`. Set a one-hour application session. Use an
   Allow policy with **Emails** containing the individual approved addresses.
   Enable **Independent MFA** for this application and require a security key or
   authenticator app. An emailed PIN can be the first factor. Apply the policy
   to every approved address. Keep the application free of Bypass or Service
   Auth policies and confirm the Access application has its intended hostname.
2. Record the Zero Trust team slug and application AUD. Copy
   `ops/access.env.example` to a mode-0600 `.access.env`. Set the same explicit
   viewer and operator emails, the team, the AUD, a fresh random form secret,
   and absolute inventory and socket directory paths. Leave
   `ACCESS_CONTROL_SOCKET` empty for the first activation. The existing live
   snapshot directory can be mounted read-only; the two dashboard databases
   are separate. Create an empty executor socket directory with mode 0750 owned
   by the host deployment user and group. The origin verifies signed RS256
   assertions and rejects unsigned identity headers and Basic Auth.
3. Create a new **remotely managed** Cloudflare Tunnel named
   `vlyntro-deploy-access`. Store its connector token in a mode-0400 file owned
   by the deployment user. Set `TUNNEL_TOKEN_FILE`, `TUNNEL_UID` (the owner's
   numeric UID), and `INVENTORY_GID` (the snapshot and socket GID). Start the
   dashboard and tunnel from the Phase 2 checkout using:

   ```sh
   docker compose --env-file .access.env -f compose.access.yaml config --quiet
   docker compose --env-file .access.env -f compose.access.yaml --profile tunnel up -d
   ```

4. Publish the tunnel route for `deploy.vlyntro.com` with service
   `http://dashboard:8080`. Set the Host header to `deploy.vlyntro.com`, enable
   **Protect with Access**, and set the team and AUD. The expected remotely
   managed ingress JSON is in `ops/cloudflare-ingress.json`. Verify the saved
   route requires Access JWT validation and ends with an HTTP 404 catch-all.
   Use only the proxied DNS record for this tunnel. The dashboard and connector
   have no published ports and run on their own Compose network.
5. From a browser on a different network, test an anonymous redirect, denial
   for an unlisted address, an MFA prompt and success for an approved address,
   and a read-only session for a viewer. Repeat the approved sign-in on mobile.
   Check that origin IP requests and unsigned headers cannot open the app and
   that CRM and the shared Caddy routes remain healthy.
6. Rollback removes this hostname's tunnel route, then stops only
   `vlyntro-deploy-access`. Preserve the Access policy until DNS withdrawal has
   propagated. The SSH preview is independent of this stack.

[Cloudflare Access MFA](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/mfa-requirements/)
· [Protect with Access](https://developers.cloudflare.com/reference-architecture/design-guides/identity-gated-edge/)

## Restricted execution

The web process has no Docker socket, host SSH credential, backup mount or
worker SQLite access. The executor listens on a Unix socket in its own
directory. It independently verifies the Access assertion and roles. A
single worker serializes requests, waits for a typed actor-bound confirmation
and checks project policy before queueing and again before executing. An
operation interrupted by a worker restart or an uncertain Docker result is held
for human reconciliation.
The private journal records requester, project, action and status. Use a
separately retained SQLite copy if audit records need to survive host loss.

For deployment, run the executor as a controlled host service under the
existing deployment account with its existing local Docker privileges. Put
the Access settings and the policy file under that account's control, outside
the dashboard mounts. Example launch command, with environment supplied by
the host service manager:

```sh
python3 -m venv .executor-venv
.executor-venv/bin/pip install -r requirements.txt
nice -n 10 .executor-venv/bin/python executor.py \
    --state /protected/path/control-state \
    --socket /protected/socket-directory/worker.sock \
    --policy /protected/path/control-policy.json
```

The provided `ops/vlyntro-executor.service` gives a host administrator a
supervised default with resource limits. Install reviewed source and its
virtual environment under `/opt/vlyntro/deploy-control`, and place the private
environment and project policy in `/etc/vlyntro-deploy/`. Start the unit before
binding `/run/vlyntro-deploy-control` into the dashboard. The unit starts with
development actions disabled.

The real socket parent must exist, be searchable by the deployment group,
and be writable only by the worker owner. Set `ACCESS_CONTROL_SOCKET` to
`/control/worker.sock` in the dashboard configuration when the executor is
ready. Keep state mode 0700. A socket-only mount to the dashboard keeps backup
data and the worker journal private. Docker membership confers host-root-level
power. Use a reviewed, supervised host deployment and hold the executor's
policy and code outside the web process's write access.

On `vlyntro-dev`, the existing deployment account runs the worker from
`~/.local/share/vlyntro-deploy-access/`. A locked entry in that account's
crontab restarts it if it exits. `control-state/` stores the private journal
and backups, and `control-policy.json` lists the protected projects. The
approved owner can register servers and save migration rehearsal plans through
the dashboard. To return the dashboard to inventory-only mode, clear
`ACCESS_OPERATORS` and `ACCESS_CONTROL_SOCKET` in `.access.env` and recreate
only the dashboard service. Retain the worker journal for audit and recovery.

Only explicitly approved development projects can run state changes. Caddy,
both existing CRM projects and Deploy's stacks are hard-protected. Production
migration and permanent deletion have no execution paths. Use the existing CRM
release pipeline for production.

Use `ops/control.example.json` as the policy format. Review the exact resolved
Compose project, including env files, includes, image digests, mount sources and
service behavior. Set `compose_sha256` to the SHA-256 of the exact output of
`runtime.configuration(project, compose_files)` using the worker's environment.
This output can contain secrets. Pipe it directly into a hash and avoid printing
or recording it. Pass `--enable-development-operations` only upon approval of
the listed development services. Redeploy uses a preloaded digest, with no
build, pull or dependency restart. Log views are opt-in per service and only
available to operators. Review log output at its source before enabling access.
Best-effort line filtering does not make arbitrary logs safe.

## Backup and recovery scope

The executor supports a logical PostgreSQL 17 backup and project-owned local
Docker named volumes. Stop files' writers before a storage backup. Archive
stops the approved service, backs up its configured data and retains the original
container and volume. Restore archive verifies the backup checksums and starts
that same container, using its retained storage. Recovery from the backup itself
uses an isolated destination. The backup set is capped at 128 MiB per job and
stored in the worker's private data directory, with a 1 GiB aggregate limit. Transfer backups to an approved
encrypted off-host store before relying on them for recovery.

Hosted CI exercises the operator queue against an isolated Compose project. It
restores the PostgreSQL dump in a new network-disabled database container and
extracts the named-volume archive into a new volume. Both restorations are
checked against fixture contents. These fixtures contain no customer data.

On November 25, 2026 Pacific, the latest Vlyntro CRM dump was also restored
on vlyntro-dev in a fresh, network-disabled PostgreSQL 17 container with
tmpfs storage, a 112 MiB memory limit and a 0.10 CPU limit. The restore
verified 62 public tables and 19 applied migrations. The temporary
container was removed. Original container IDs matched and CRM's public
application and database health checks passed.

Summit uploads and off-host backup recovery remain unverified. Record
those rehearsals and operator approval before enabling production cutover.

Server registration creates a pending inventory record. It grants no connection
and accepts no credentials. The migration form records an isolated rehearsal
plan, including its source and intended destination. Provisioning, host
enrollment, data transfer and production cutover are separate operator steps.

## Host and CI capacity

Verified vlyntro-dev with the existing CRM SSH connection. The host reported
approximately 630 MiB available memory and 510 MiB swap in use on one vCPU.
The access dashboard and tunnel have explicit CPU, memory and PID limits. Keep
image builds and recovery rehearsals on isolated infrastructure.

The two active Mac Studio runner registrations are scoped to other
repositories. Keep the two-job operating limit and use the hosted workflow
while a dedicated Linux ARM64 slot is unavailable. When available, register a
dedicated repo-scoped runner with the `vlyntro-deploy-mac-studio-linux-arm64`
label and enable `MAC_STUDIO_CI`. The workflow only routes an owner dispatch
from `main` to that runner.
