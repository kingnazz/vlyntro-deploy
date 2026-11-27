# Phase 3 security review

Scope: every privileged path in this branch, including the Phase 2 paths it
keeps. Method: code review against the threat model below, adversarial unit
tests (`test_protocol.py`, `test_fleet.py`, `test_package.py`,
`test_lifecycle.py`, `test_console.py`) and end-to-end runs on disposable
containers (`ops/verify-operations.py`, `ops/verify-demo-to-production.py`).

## Threat model

1. An anonymous internet user.
2. An authenticated viewer who is not an operator.
3. A compromised or malicious customer CRM container.
4. A compromised managed server (root on one VPS).
5. A compromised controller or dashboard container.
6. A tampered network path between agent and controller.
7. A leaked database file or backup.

## Privileged operations and their controls

| Operation | Who can start it | Controls |
| --- | --- | --- |
| Any dashboard page | Access-verified viewer | Cloudflare Access with MFA at the edge; RS256 assertion re-verified at the origin and again by the controller; strict CSP, no script; no-store. |
| Any form action | Operator | Exact `Origin`, CSRF token bound to the assertion, per-route field allowlist and size cap, operator role checked by dashboard and controller. |
| Agent action (start, stop, provision, route, transfer, go-live…) | Operator via typed confirmation or one-click for non-destructive provisioning | Controller re-checks policy at execution; command signed (Ed25519, domain-separated), addressed to one server, 10-minute expiry; agent verifies against pinned key, journals before acting, enforces its root-owned policy. |
| Packaged provisioning | Operator | Manifest schema with unknown keys refused; images by digest from allowlisted registries; Compose rendered by the agent with fixed hardening; project name prefixes; per-server project cap. |
| Resource change | Operator, typed confirmation | Structured spec only; capacity and budget analysis; stale-preview refusal; v2 fingerprint keeps non-resource edits blocked; settle window and automatic rollback. |
| Promotion stages | Operator; go-live and demo retirement need typed phrases | Readiness gate (sale closed or reasoned override), DNS verified from the destination or reasoned override, counts compared, rollback available. |
| VPS bootstrap | Operator, typed confirmation | Host key fingerprint confirmed against the provider console; `StrictHostKeyChecking=yes`; fixed script with shell-quoted values; key single-use and removed; private half erased. |
| Enrollment | Server holding a one-time code | Code valid one hour, single use, proven by HMAC (never sent); agent proves key possession; controller fingerprint pinned by the agent. |
| Credential reveal | Operator | Sealed copy readable only by the controller, deleted after 24 hours, every reveal journaled. |
| CRM sales event | Vlyntro CRM | Service token at the edge and gateway; HMAC over exact bytes; 5-minute window; idempotent ids; forward-only stage changes. |
| Revoke or remove a server | Operator, typed confirmation | Revoked keys rejected immediately; pending commands cancelled; removal only after revocation. |

No route executes shell text, accepts Compose or YAML from the web, or passes
secrets on a command line: job secrets travel in the environment of a single
`docker compose run`, and the gate password reaches Caddy on standard input.

## Results by threat

- **Anonymous / viewer.** No page renders without a valid assertion; viewers
  see data but no forms, and the controller refuses operator routes even if a
  viewer forges a form. `external:` routes are unreachable from the dashboard.
- **Malicious CRM container.** It runs without capabilities, with
  `no-new-privileges`, limits, no host mounts and no Docker socket. A demo has
  no egress; production egress is the customer's own server. It can corrupt its
  own data and lie in its job output; import counts are checked against the
  export and synthetic rows are verified absent.
- **Compromised server.** Its agent key signs only its own telemetry and
  results. It cannot decrypt other servers' transfers (each is sealed to its
  destination) and cannot read relay blobs not addressed to it. Revocation is
  immediate.
- **Compromised controller.** It can sign any command, but each agent still
  enforces its own policy, so it can only run approved actions on approved or
  agent-rendered projects, with images from allowed registries. It can open
  sealed credential copies for 24 hours and relay ciphertext it cannot read
  unless it is also the destination. Treat the controller host as sensitive.
- **Network tampering.** Envelopes and commands are signed; replays fail the
  sequence and time checks; transfers are authenticated encryption with
  per-chunk counters and a final flag.
- **Leaked database.** Holds public keys, sealed values, hashes of enrollment
  codes and the journal; no plaintext passwords or production secrets. A leaked
  `controller-identity.json` would let an attacker sign commands, so it is
  `0600` and belongs in the encrypted state backup only.

## Defects found and fixed during this phase

| Defect | Fix |
| --- | --- |
| Docker 29 evaluates inspect templates against raw JSON; optional fields failed collection. | Allowlisted projection of raw inspect output; environment never copied. |
| Compose `--wait` returns at the first healthy check, so a limit that OOM-kills a service later went unnoticed. | Settle window after applying limits, with automatic rollback. Verified on real containers. |
| Compose adds an empty `deploy.placement`, which broke the fingerprint after resource edits. | Empty deploy sections are normalised before hashing. |
| The bootstrap interpolated values into a `su -c` string. | Values pass through the environment and are only expanded as quoted words. |
| A fresh server showed "online" before its first report. | Presence starts at the first signed report. |
| Promotion stages could stall when a controller-side failure skipped observers, or when a new project was not yet reported. | Controller outcomes notify observers; the pump waits for the destination's report. |
| The agent's `umask 077` made proxy site files unreadable to a capability-less Caddy. | File modes are set explicitly. |

## Independent review of the agent side

A second reviewer read `agent.py`, `instances.py`, `package.py`, `relay.py`,
`runtime.py`, `promotion.py` and `onboarding.py` against the threat model above,
with "a hostile package manifest" and "a compromised controller" as the main
attackers. All fixes have regression tests in `test_hardening.py`, and fixes 4
and 13 are also exercised on real containers by the acceptance test.

| # | Severity | Finding | Resolution |
| --- | --- | --- | --- |
| 1 | Critical | Manifest job env could set `PATH` (and `LD_*`, `DOCKER_*`, …) for the host's Docker CLI, which was started by bare name, so a package could run a program of its choosing as the agent user. | Docker runs by absolute path with a fixed `PATH`; process-level names are refused by `runtime.docker` and by manifest validation. |
| 2 | High | The access-gate user name from the controller was written into the Caddyfile unchecked, so a newline could add proxy directives. | Agent-side `[a-z0-9-]{1,32}` check; `site()` re-validates the gate and every hostname. |
| 3 | High | Compose interpolated `$` in manifest commands and health checks from the CLI's environment, which carried the agent's own service token. | The CLI no longer inherits the agent's environment, and every `$` in rendered Compose files is literal. |
| 4 | High | Resume and route dropped the demo access gate unless a login came with the command; a password rotation on production added one. | The gate is kept on the server (`gate.json`, 0600) and reused; a rotation keeps an existing gate and never adds one. Verified with pause and resume on real containers. |
| 5 | Medium | A route after go-live re-rendered without the operator-supplied production keys. | Supplied values are kept beside `app.env` (same exposure) and reused by later renders. |
| 6 | Medium | Teardown swallowed a failed `compose down` and forgot the project; the transfer volume (job-only profile) was never removed. | Strict teardown keeps the registry entry until Docker confirms; `down` includes the jobs profile; provision refuses a name with leftover containers or volumes. Found a real leftover in testing. |
| 7 | Medium | A lost final result was never resent, so the job stayed in review and a later success was discarded. | The agent journal resends unacknowledged results; the controller accepts a definitive result over the sweep's guess until an operator acknowledges it. |
| 8 | Medium | A transfer stage that could not be queued leaked a 4 GiB relay reservation every second. | The reservation is discarded when queuing fails. |
| 9 | Medium | Retrying a failed production provision collided with the failed instance row forever. | The failed row is replaced. |
| 10 | Medium | Receiving a transfer read the whole archive into the agent's 192 MB memory limit. | The archive file is streamed to Docker as stdin. |
| 11 | Medium | One unexpected exception stopped the controller worker; a hung bootstrap kept its SSH key. | The worker and pumps survive any exception; bootstrap erases its key in all outcomes; restarted controller jobs are held for review. |
| 12 | Low | Rollback reported success when its jobs could not be queued, and could race an in-flight go-live. | Rollback refuses while either project has active work and fails if nothing could be queued. |
| 13 | Low | The data selection could be approved before (or after a failed) dry run; old export files could travel. | Approval requires a finished count of the same scopes; the transfer volume is emptied before each export and receive. |
| 14 | Low | A compromised controller can add its own key as a transfer recipient. | Design limit, accepted (see below). |
| 15 | Low | Relay checksum reset was rolled back; route accepted empty hostnames and restarted before the proxy validated; console teardown could not pass the agent's confirmation; the certificate email reached the Caddyfile unchecked. | Each fixed. |

## Residual risks and gaps (not built in this phase)

- **Compromised controller and transfers.** Transfer recipients come from the
  controller, so a compromised controller could read customer data in transit.
  Pinning the allowed recovery keys in each agent's local policy would narrow
  this; until then the controller's identity key is the crown jewel.
- **Phase 2 projects and file races.** For root-policy (non-packaged) projects,
  Compose re-reads the project files between the fingerprint check and `up`.
  Keep those files root-owned and not writable by other users.

- **Offsite backups.** Policies are created when a customer goes live, but the
  encrypted offsite executor and restore tests are not built. Until they are,
  production data is protected only by on-server backups. Highest priority next.
- **Controller self-backup.** Not automated. The disaster recovery runbook gives
  an interim manual procedure.
- **Alert rules and notifications.** Alerts are derived on page load; there are
  no thresholds, notifications or acknowledgements yet.
- **Releases.** Digest-pinned upgrades with GitHub OIDC are designed but not
  built; packaged instances are upgraded by re-provisioning.
- **Single operator.** With one approver, typed confirmation is the only second
  factor on approvals; add a second approver when one exists.
- **Wildcard demo certificates.** Each demo hostname obtains its own certificate,
  which can hit Let's Encrypt rate limits; use a DNS-01 wildcard certificate
  once demos are frequent.
- **Docker isolation** is a shared-kernel boundary. See the architecture
  document for workloads that need a dedicated VPS.
