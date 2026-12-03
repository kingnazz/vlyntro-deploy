# Vlyntro Deploy

Private control panel for taking custom CRMs from a branded demo to the
customer's own production server, and managing them afterwards across any
number of Linux servers.

**Phase 5:** the [plan](docs/phase-5/plan.md) (verified provider capabilities, spending approval, stages and status) and the
[security notes](docs/phase-5/security-review.md).

**ArcArchive:** [fresh-VPS preflight and integration plan](docs/arcarchive/fresh-vps.md).

**Phase 3:** start with the [architecture](docs/phase-3/architecture.md), the
[package contract](docs/phase-3/package-contract.md), the
[deployment](docs/phase-3/runbook-deployment.md) and
[disaster recovery](docs/phase-3/runbook-disaster-recovery.md) runbooks, the
[security review](docs/phase-3/security-review.md) and the
[Vlyntro Dev and ArcSales migration checklist](docs/phase-3/migration-checklist.md).
`python3 ops/preview.py` serves the console with synthetic data;
`ops/verify-demo-to-production.py` runs the whole journey on disposable
containers (CI runs it on every pull request).

## Phase 1 and 2: single-host inventory and preview

Private infrastructure dashboard for vlyntro-dev. It displays Linux resources,
Caddy routes, Git checkouts, containers, database services, storage and listeners.
Application health combines HTTPS and Docker checks. Deployment history combines
Vlyntro CRM's release ledger with container replacements observed after setup.

## Local preview

Use Python 3.10 or newer. Generate two independent long values with
`openssl rand -hex 32`, export them as `ADMIN_PASSWORD` and `CSRF_SECRET`, set
`DEMO_MODE=1`, and run `python3 app.py`. Open http://127.0.0.1:8080 as
`admin`. Keep separate databases for demo and live data.

```sh
bash ops/verify.sh
bash ops/verify-preview.sh    # Docker and recent Docker Compose required
```

The existing Dokploy-only inventory and lifecycle labels remain available
through `DOKPLOY_URL` and `DOKPLOY_API_KEY`. The live preview uses
`INVENTORY_FILE` and disables provider access and lifecycle writes.

## Live preview

The vlyntro-dev preview is served as **deploy.vlyntro.com** on the server's
loopback port 8443. It uses a separate Caddy instance with a private CA. The
shared Caddy instance handles the existing sites. Public DNS for the preview
is absent. Access requires the existing authorized SSH connection, the private
CA certificate, and the preview's independent Basic Auth password.

From the Mac Studio, reuse the existing CRM SSH key and pinned host identity:

```sh
ssh -N -L 127.0.0.1:8443:127.0.0.1:8443 \
  -i ~/.ssh/vlyntro-crm-actions -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o ExitOnForwardFailure=yes vlyntro-deploy@162.35.14.137
```

In a second terminal fetch the public CA certificate over that same verified
SSH connection. Use the preview password from the protected `.env` on the
server. Curl prompts for it interactively.

```sh
ssh -i ~/.ssh/vlyntro-crm-actions -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  vlyntro-deploy@162.35.14.137 'cat ~/.local/share/vlyntro-deploy-preview/preview-ca.crt' > preview-ca.crt
curl --cacert preview-ca.crt --resolve deploy.vlyntro.com:8443:127.0.0.1 \
  --user admin https://deploy.vlyntro.com:8443/
```

Use a dedicated browser profile with the private CA and resolve the hostname
to loopback to view it in a browser. If team access is needed, set up a
managed identity-aware private ingress and verify anonymous denial before
publishing the hostname.

## Operation

The deployment lives at `~/.local/share/vlyntro-deploy-preview` under the
existing CRM deployment account. Its tagged user cron job runs
`bash ops/run-collector.sh` every minute. The collector reads host metadata,
uses allowlisted TLS health probes, and atomically replaces `inventory/snapshot.json`
with group-readable permissions. The dashboard polls the read-only directory,
marks stale or partial data, and writes its observed release history to its
own SQLite volume. The web container has no published port, Docker socket,
or SSH credential. Its preview proxy binds only to host loopback.

To stage another instance, copy the source and use
`ops/inventory.example.json` as `inventory.json`. Create the `inventory/`
directory with mode 0750. In a mode-0600 `.env`, set two independent secrets,
`INVENTORY_DIR` to the absolute directory path, and `INVENTORY_GID` to its
numeric group. The proxy requires a readable `ops/Caddyfile.preview` file
(mode 0644 in the protected project directory). Run the collector once to
verify all sources and seed the first snapshot. Use an unused loopback port,
validate the Compose project and Caddy configuration, and test unauthenticated
and authenticated requests before scheduling the collector.

To stop the preview, remove the single cron entry tagged
`# vlyntro-deploy-preview` and use
`docker compose -p vlyntro-deploy-preview -f compose.preview.yaml stop` from
its project directory. That retains the dashboard history and private CA.
Use SQLite's online backup API to back up the history volume. Keep the proxy
CA private and store its cert separately for operators.

See the [server audit](docs/server-audit.md) for the read-only findings and
recovery checks.

## CI

Every check runs on the Mac Studio worker only: this repository's own isolated Linux ARM64 VM with rootless
Docker (runner label `vlyntro-deploy-mac-studio-linux-arm64`). There is no GitHub-hosted fallback.

- **Trigger gate.** Only the owner's pushes to `main`, manual runs, the owner's own pull requests, or a pull
  request the owner approved reach the worker. An approval runs exactly the approved commit.
- **Jobs, in order.**
  1. The unit suite, the Compose preview check and the Access check.
  2. The Phase 2 Compose operations rehearsal.
  3. The Demo-to-Production acceptance, then the application acceptance (`ops/verify-applications.py`).
  4. The backup and disaster recovery acceptance, including the uncertain-commit restore cases and development copies.

  The acceptance jobs run one after another on the worker's daemon. Each still runs when an earlier one fails.
- **Rootless Docker.** `ops/docker-netns.sh` runs them inside the rootless daemon's user and network namespaces,
  so they reach container addresses without root on the VM.
- **One job at a time.** Keep the runner registration to one concurrent job. The acceptance tests share the
  daemon and its test registry on `127.0.0.1:5000`.
- **Worker packages.** Besides Docker with Compose and Buildx, the VM needs `python3-venv`, `curl`, `openssl`,
  `openssh-client` (for `ssh-keyscan`) and `util-linux` (for `nsenter`).

## Phase 2

For Cloudflare browser access, the restricted project executor, and backup
rehearsals, see the [Phase 2 operator runbook](docs/phase-2.md).

Install the pinned requirements before running Python tests
(`python3 -m venv .venv` followed by `.venv/bin/pip install -r requirements.txt`).

The [read-only browser dashboard](https://deploy.vlyntro.com/) now uses
Cloudflare Access with MFA. The SSH preview remains available for operators.
