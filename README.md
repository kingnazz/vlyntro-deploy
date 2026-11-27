# Vlyntro Deploy

Private control panel for taking custom CRMs from a branded demo to the
customer's own production server, and managing them afterwards across any
number of Linux servers.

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

GitHub-hosted Linux validates every PR and main branch push, including an
isolated Docker build and HTTPS authentication test. The same Python suite
can run on the existing Mac Studio Linux ARM64 VM. The optional manual
Mac Studio job is restricted to an owner dispatch of `main` and requires an
online repository-scoped runner with the
`vlyntro-deploy-mac-studio-linux-arm64` label plus `MAC_STUDIO_CI=true`.
The existing Mac registrations are scoped to other repositories, and the
Studio's operating limit is two active runner jobs. Activate the workflow
only once a slot and an isolated repository registration are available.

## Phase 2

For Cloudflare browser access, the restricted project executor, and backup
rehearsals, see the [Phase 2 operator runbook](docs/phase-2.md).

Install the pinned requirements before running Python tests
(`python3 -m venv .venv` followed by `.venv/bin/pip install -r requirements.txt`).

The [read-only browser dashboard](https://deploy.vlyntro.com/) now uses
Cloudflare Access with MFA. The SSH preview remains available for operators.
