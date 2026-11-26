# Vlyntro Deploy — v0.1

Private infrastructure control plane. Read-only provider inventory with local lifecycle metadata; not production-ready.

## Local preview

Python 3.10+; no dependencies. Generate independent ADMIN_PASSWORD and CSRF_SECRET values using openssl rand -hex 32, export them, set DEMO_MODE=1, then run `python app.py`. Open http://127.0.0.1:8080. Username: admin. Keep the preview on loopback. Run `python -m unittest -v`.

## Live inventory

Set DEMO_MODE=0, DOKPLOY_URL (HTTPS origin), and DOKPLOY_API_KEY in a protected .env file. Never commit secrets. Docker Compose binds to loopback; use private MFA-protected access. Live API and Docker deployment remain untested. Services outside Dokploy are not automatically discovered. Lifecycle labels are metadata only and do not change runtime. Separate demo and real data volumes. Back up SQLite independently.

## Roadmap

1. Audit vlyntro-dev read-only with audit-host.sh, using existing authorized CRM SSH access. Record redacted inventory, proxy routes, application ownership, storage and backups.
2. Validate patched Dokploy on separate isolated infrastructure; do not install over existing Caddy.
3. Harden identity, roles, rate limiting, production HTTP server, audit logging and backups. Add legacy inventory adapter and resource monitoring.
4. Add queued, idempotent start/stop/redeploy jobs, scoped credentials, explicit confirmations and per-project locks.
5. Implement migration: capacity check, encrypted verified backup, tested restore, destination health checks, write freeze, final sync, DNS cutover and rollback. Keep source until approved cleanup.
6. Implement suspension, archive and restore; deletion requires verified backup or documented destruction policy, typed confirmation, production protection and retention/hold checks. Never delete GitHub repositories by default.
7. Integrate signed replay-safe CRM purchase webhooks, payment reconciliation and approval queue. CRM must not receive infrastructure credentials.

Official API: https://docs.dokploy.com/docs/api
