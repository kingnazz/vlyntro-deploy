# Phase 3 architecture

Vlyntro Deploy is a private control panel for taking custom CRMs from a demo to
a customer's own production server and managing them afterwards. It runs on
`vlyntro-core-01` and manages any number of Linux servers through outbound
agents. This document describes the shipped design; the
[plan](plan.md) records the audit and the decision behind it.

## Topology

```
               Cloudflare Access                         Cloudflare Access
      deploy.vlyntro.com (people, MFA)        agents.vlyntro.com (service tokens only)
                     │                                          │
                     └──────────── Cloudflare Tunnel ───────────┘
                                         │ outbound only
  vlyntro-core-01 ───────────────────────┼──────────────────────────────────────
   ┌─────────────┐   worker.sock   ┌───────────┐   agent.sock   ┌──────────┐
   │ dashboard   │────────────────▶│controller │◀───────────────│ gateway  │◀── HTTPS from
   │ no Docker   │ Access JWT      │ no Docker │ signed         │ stateless│    remote agents
   │ no secrets  │ re-verified     │ queue,    │ envelopes      │ re-checks│    and Vlyntro CRM
   └─────────────┘                 │ journal,  │                │ token    │
                                   │ relay     │◀──┐            └──────────┘
                                   └───────────┘   │ agent.sock (host directory)
                                                   │
   ┌────────────────────── host ───────────────────┴───────────────────────────┐
   │ agent (systemd, Docker group, root-owned policy)                          │
   │ managed Caddy ── edge networks ── demo-* and crm-* packaged instances     │
   └───────────────────────────────────────────────────────────────────────────┘

  customer VPS (one per customer, any provider)
   agent ──outbound HTTPS──▶ agents.vlyntro.com      managed Caddy ── crm-<customer>
```

No server accepts inbound management connections. The only SSH the system
ever makes is one bootstrap session per new server, with a pinned host key and
a single-use key that the bootstrap removes.

## Trust boundaries and keys

| Holder | Key or secret | Can | Cannot |
| --- | --- | --- | --- |
| Operator | Access session with MFA | Queue reviewed actions, approve gates, reveal credentials (audited) | Bypass typed confirmations; reach agents directly |
| Dashboard | Form secret | Render pages, forward the operator's Access assertion | Touch Docker, read secrets, sign commands |
| Controller | Ed25519 command key, X25519 box key, relay ciphertext | Sign commands, seal values for agents, keep the journal | Exceed any agent's local policy; read data sealed to agents |
| Gateway | none | Relay bytes after re-checking the service token | Anything else |
| Agent | Ed25519 + X25519 keys (0600), Docker group | Run fixed actions on approved projects | Accept unsigned or misaddressed commands; widen its root-owned policy |
| Offline recovery key | X25519 private key, kept off Deploy | Decrypt transfers and backups if Deploy is lost | Nothing online |

Every privileged event is written to a hash-chained journal in the
controller's database (`schema.verify_chain`). The audit page shows whether
the chain verifies.

## Components

| Module | Role |
| --- | --- |
| `app.py`, `console.py`, `pages.py`, `charts.py`, `style.css` | Dashboard: server-rendered, no JavaScript, strict CSP. |
| `executor.py`, `schema.py`, `features.py` | Controller: queue, approvals, journal, views; upgrades Phase 2 databases in place. |
| `fleet.py`, `metrics.py`, `isolation.py` | Registry, enrollment, telemetry, command delivery, time series, forecasts, isolation audit. |
| `protocol.py`, `vault.py`, `relay.py` | Signed envelopes and commands, streaming encryption, ciphertext relay. |
| `agent.py`, `collect_host.py`, `runtime.py`, `instances.py`, `resources.py` | Agent: telemetry, local policy, Phase 2 Compose actions, packaged instances, resource overrides. |
| `package.py` | Package manifest validation and Compose rendering ([contract](package-contract.md)). |
| `lifecycle.py`, `promotion.py`, `onboarding.py` | Customers, demos and CRM events; guided promotion; VPS onboarding. |
| `gateway.py` | Stateless HTTP relay for agents and CRM events. |

## Main flows

**Telemetry and commands.** Each agent sends a signed snapshot every minute
(timestamp window, strictly increasing sequence, nonce) and polls every few
seconds. Commands are signed by the controller, addressed to one server,
expire after ten minutes, and are journaled by the agent before it acts, so a
redelivered or interrupted command never runs twice; an interrupted one is
held for review.

**Demo.** The operator picks a template and customer. The controller chooses
an online host with packaged instances enabled, assigns
`<name>.<demo domain>`, generates a login, seals it to the agent (and to
itself for a 24-hour audited reveal) and queues `provision`. The agent renders
the project, creates an internal edge network, pulls digest-pinned images from
allowed registries, runs migrate, seed and login jobs, starts the services and
writes a gated Caddy route. Expired demos pause automatically.

**Promotion.** A twelve-stage plan (readiness, data selection, export, encrypted
transfer, staged production provisioning, verified receipt, import with count
matching, verification, customer domain with DNS checked from the new server,
go-live approval, demo retirement, handover). Transfers are encrypted to the
destination agent and pass through the controller relay as ciphertext with a
per-file checksum manifest. Rollback pauses production and resumes the demo.

**Onboarding.** Register the server, paste the generated public key at
purchase, record the address, confirm the scanned host-key fingerprint, approve
the bootstrap. Docker, a locked `vlyntro-agent` account, the agent (a
checksummed bundle of the running controller's code), a root-owned policy, the
managed Caddy, a firewall and SSH hardening are installed in one session; the
key is removed and the controller erases its half.

**Resources.** Limits are a Deploy-managed Compose override in the project's
file set, so plain redeploys keep them. Changes are validated against host
capacity and planning budgets, previewed as a diff, applied by recreating only
the listed services, watched through a settle window and rolled back on
failure.

## Why outbound agents instead of extending the Phase 2 executor

The Phase 2 executor ran beside the dashboard with Docker access and handled
dashboard requests in the same process. Reaching more servers that way means
either holding SSH keys with Docker access to every server, or exposing an
executor on each one. Both make the control plane equivalent to root
everywhere. Outbound agents need no inbound access, keep every server's limits
in a policy that only that server's root can edit, and still reuse the Phase 2
queue, confirmations and Compose operations. The Phase 2 in-process path
remains for the existing `vlyntro-dev` deployment.

## CI and the Mac Studio

Hosted Linux runners run the unit suite, the Phase 2 Compose rehearsal and the
Demo-to-Production acceptance test, and build the image without publishing it.
Production images must be built by CI and referenced by digest; no server
builds images.

Moving Deploy's CI to the Mac Studio is possible but not recommended yet. The
existing runner registrations are scoped to other repositories and the Studio
is limited to two concurrent jobs. The acceptance test needs a disposable
Docker daemon, privileged enough to run Caddy, PostgreSQL and an sshd target,
so it belongs on an ephemeral Linux VM, not on the shared macOS host. When a
slot is available, register a repository-scoped, ephemeral Linux ARM64 runner
in a VM with the `vlyntro-deploy-mac-studio-linux-arm64` label, keep it to one
concurrent job, and keep the existing owner-only dispatch gate.

## Docker isolation limits

Containers share the host kernel. Deploy narrows what each project can reach
(per-project networks, no egress for demos, dropped capabilities,
`no-new-privileges`, memory, CPU and process limits, no host mounts or Docker
socket), and the isolation audit flags projects that weaken this. It does not
make co-hosted workloads safe against a kernel or runtime escape.

Run these on a dedicated VPS rather than a shared host:

- every customer's **production** CRM (the default in the promotion flow);
- anything handling regulated or contractually isolated data;
- workloads that run customer-supplied code or plugins;
- ArcSales' outreach sending, so its IP reputation and rate limits are its own;
- anything that needs host-level changes (kernel parameters, custom firewall rules).

Shared hosts are appropriate for demos, internal tools and Deploy itself.
