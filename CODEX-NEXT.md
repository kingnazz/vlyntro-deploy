# Codex execution brief

Use the existing authorized SSH configuration for Vlyntro CRM to audit vlyntro-dev. Check the configured SSH alias and known host identity; reuse the existing connection from the operator's machine without copying private keys or credentials into this repository. Do not disable host verification. If the existing access is unavailable, report that blocker.

Run `bash audit-host.sh` remotely through the authorized connection (or stream it over SSH). Inspect existing Caddy sites, ports, processes, databases, volumes, backups, application dependencies and ownership using read-only commands. Review output locally; commit only redacted findings. No installing, restarting, firewall changes, DNS changes, or production migrations during the audit.

Repository: kingnazz/vlyntro-deploy. Review the foundation and run `python -m unittest -v`. Add CI using the trusted Mac Studio runner only after confirming the correct runner labels and security model; never install a runner on production infrastructure. Review current Dokploy version and advisories. Propose separate management VPS topology and clean disposable deployment target. Do not purchase infrastructure or make DNS changes without approval. Validate the sample CRM backup, restore and migration on isolated infrastructure before enabling destructive actions. Report evidence and risks in a pull request.
