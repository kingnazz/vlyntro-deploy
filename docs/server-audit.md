# vlyntro-dev audit

Collected November 25, 2026 Pacific / November 26 UTC using the existing CRM
deploy account and the pinned SSH host key. The account has Docker access. The
audit covered the host, running services, Docker projects and their storage,
the Caddy configuration, Git checkout metadata, and PostgreSQL catalog names.
Audit commands read metadata. The deploy account has no non-interactive sudo,
so root-only jobs, firewall rules, and off-host backup destinations could not
be confirmed.

## Workloads and routes

| Workload | Runtime | Routes and health |
| --- | --- | --- |
| Shared Caddy | Caddy 2.11.8, one running container on `vlyntro-proxy` | Owns TCP 80/443 and UDP 443. `dev.vlyntro.com` and `davidsflooring-dev.vlyntro.com` return Caddy responses. The flooring project directory is empty. |
| Vlyntro CRM | App, PostgreSQL, backup and RFP collector running. Migration job exited 0. | `crm.vlyntro.com`, `proposals.vlyntro.com` and `invoice.vlyntro.com` share the CRM app upstream. App and database Docker health were healthy. CRM `/api/health` reported version `a764ded` and healthy database, scheduler and RFPs. |
| Summit CRM | App and PostgreSQL running. Migration job exited 0. | `summit-dev.vlyntro.com` proxies to the Summit app with an authentication gate. App and database Docker health were healthy. |

The Summit and flooring hostnames had no public DNS answers at audit time.
Caddy origin probes returned 401 for Summit's access gate and 200 for the
flooring placeholder with certificate verification enabled. The other four
public probes passed. The existing Caddy configuration validated successfully.

The two active Git checkouts are `kingnazz/vlyntro-crm` at `a764ded` and
`kingnazz/summitcrm-alpha` at `5e14c5b`. Vlyntro CRM uses SHA-tagged GHCR
images and a host deployment ledger. Summit uses local app and migration
images. No Dokploy workload was found.

## Capacity, storage and listeners

| Item | Observation |
| --- | --- |
| Host | Ubuntu 26.04.1 LTS, 1 vCPU, 1.6 GiB memory, 1 GiB swap, roughly 21 days uptime |
| Resource sample | CPU 7.7% over 250 ms, 1/5/15 minute load 0.29/0.29/0.20, about 1.0 GiB memory and 512 MiB swap used |
| Disk | 40 GiB device, 38 GiB ext4 root with 21 GiB used and 16 GiB available, separate ext4 boot and swap |
| Containers | Nine total, seven running and two successful one-shot migrations |
| Largest container memory samples | CRM app 266 MiB, Summit app 142 MiB, RFP collector 93 MiB |
| Databases | Two private PostgreSQL 17 containers. Catalogs were `vlyntro_crm` and `summit_crm`, plus each server's default `postgres` database. |
| Docker volumes | Six local volumes. CRM and Summit have one database volume each, Summit has an uploads volume, Caddy uses two config/TLS volumes, and the CRM backup image has an anonymous volume. |
| Bind mounts | Caddyfile, CRM backup directory and backup script. |
| Ports | Host TCP 22, 80 and 443, and UDP 443. Local DNS 53, NTP 323 and DHCP client 68. App 3000, PostgreSQL 5432 and Caddy admin 2019 were internal to container networking. |
| System services | 23 running, including Docker/containerd, SSH, Fail2ban, cron, NTP, system logging and automatic updates. |

Vlyntro CRM had approximately 108 MiB of local daily and pre-deploy dumps.
The latest daily dump at audit time was approximately 4.8 MiB and
`pg_restore --list` parsed 550 catalog entries. The repository
documents 14-day local retention and separate off-host retention. A readable
host backup directory and a documented restore procedure provide evidence of
backup intent. Off-host durability, a restore from the remote copy, and Summit
database and attachment recovery remain unverified.

## Managing the current stacks

Continue using each stack's existing release path. Vlyntro CRM already
serializes updates, builds images in GitHub Actions, takes a pre-deploy dump,
updates the app by SHA, and records the result. Preserve the Summit checkout,
its local images, and the existing shared proxy network. The preview uses
a separate Caddy instance and a loopback port, leaving port ownership and the
existing shared Caddy configuration in place.

Before enabling migration or runtime actions, test both database restores and
Summit uploads in isolated infrastructure. Record the backup used, restoration
time, schema and file checks, smoke checks, and rollback evidence. Exercise
Caddy configuration validation and rollback with the staging proxy before
applying any additive route to the live proxy. The host's existing swap use and
single CPU make an isolated management VPS a better candidate for evaluating
Dokploy. Check upstream releases and advisories before selecting a version.
At audit time GitHub listed v0.31.4 as latest. The dashboard needs no Dokploy
installation to observe these stacks.

- [Dokploy releases](https://github.com/Dokploy/dokploy/releases)
- [Dokploy security advisories](https://github.com/Dokploy/dokploy/security/advisories)
