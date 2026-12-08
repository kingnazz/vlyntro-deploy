# Phase 7: production releases of repository applications

Status on **December 8, 2026, 18:19 UTC**: merged (#21, #22) and released as **`phase-5.17`** on the production
dashboard, switched off. No production agent has opted in, so no application can be promoted yet. See the
[release record](../../HANDOFF.md#release-record-phase-517). The reconciliation below describes the state before the release.

Phase 6 lets an operator connect a GitHub repository, build it on the Mac Studio and run each reviewed commit as a
gated staging application. Phase 7 adds the missing last step: promote a commit that ran healthy on staging to a
production server, update it later, and roll it back, with a fail-closed path when a step does not report back.

- [Rollout and rollback](rollout.md): how to release this change and enable production releases.
- [Application checklists](app-checklists.md): what each named application needs before it can move.
- [Codex review handoff](codex-review.md): what to review, where the risk is, and how to test.
- Screenshots: [`docs/screenshots/phase-7/`](../screenshots/phase-7/) (synthetic preview data, desktop and iPhone).

## 1. Reconciled starting point

| Item | Found |
| --- | --- |
| Production (`vlyntro-core-01`, read-only probe) | `phase-5.13`, commit `360e8f94200cabaf95dc21b10d58ffae57953a77`, `ghcr.io/kingnazz/vlyntro-deploy@sha256:daca1f97ec17ce8afa84a3fead847fadc37ded5bbd3ad075b9b6579fdd79554f` on the controller, dashboard, `gateway` and `gateway-production`, all started 06:23:26 UTC. Host: 15 GB RAM, about 12.5 GB free, disk 4% used. |
| Rollback target | `phase-5.5`, `a084925c`, `sha256:da336926…`, saved pair at `/etc/vlyntro-deploy/phase5/phase6-rollback`. `/root/stage.env` names CANDIDATE 5.13 and PRODUCTION 5.5. `.phase6-rollout.lock` is the empty `flock` file `switch.sh` uses. |
| `main` | `15551e9`, merge of [#20](https://github.com/kingnazz/vlyntro-deploy/pull/20) (Connect GitHub, release template, detection, AI suggestions). [Verify 48014727335](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48014727335) and [Build 48014727279](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48014727279) green. **Merged but not deployed**: production is two PRs behind `main`. |
| Open work | [#10](https://github.com/kingnazz/vlyntro-deploy/pull/10) (ArcArchive) is a separate draft and is untouched. Issue #7 is closed. |
| Coordination | The session that owns Deploy production and the TITAN configuration is archived, so nothing on `core-01` was touched beyond read-only probes. |
| Mac Studio runner | `vlyntro-deploy-ci-arm64`: 1 vCPU, 2 GiB, 16 GB disk (63% used), hand-built rootless Docker 29.1.3, QEMU 10.2.3, **buildx downloaded unpinned at job time**, no Docker pruning (4.3 GB data root). The repository's runner docs name the wrong unit and paths. Details: [runner profile](#7-runner-profile-for-application-releases). |

## 2. Architecture decisions

1. **Promote the staged image, never rebuild.** Production runs the exact `sha256` digest that was built by the
   pinned workflow, verified, and ran healthy on staging. There is no build step on a production server.
2. **A new instance flag, `repository_release`, separate from `repository_stage`.** It runs only on the
   `production` profile and never with the staging gate. A production agent must opt in with
   `packages.repository_release: true` in its policy, and it must run Caddy. Older agents do not advertise the
   capability, so the controller cannot send them a release.
3. **A persisted release plan per promotion** (`production_releases` table): kind (`first`, `update`,
   `rollback`), ordered steps, a compare-and-set `generation` so two controller workers cannot both advance it, and a
   unique `lock` per `server/project`, so only one release can run per application. Job ids are derived from the plan, step
   and attempt, so a restarted controller adopts its own job instead of sending a second one.
4. **Stateless web releases only, for now.** Preflight refuses a manifest with a database, volumes or scheduled jobs.
   For a stateless release, a rollback is a safe image swap. Stateful production releases need the data-aware
   recovery gate of the CRM path; that is listed as future work, not half-supported.
5. **Fail closed when the outcome is unknown.** A replacement that does not report back, or reports a state the plan
   cannot classify, ends in **Needs review**. It keeps the lock and is never retried automatically. An operator
   checks the server, then records a note with the typed phrase `RESOLVED <project>`.
6. **Updates roll back automatically.** After a stop-first replacement, Deploy runs up to 10 HTTPS and health checks
   from the server, 30 s apart. If they fail, it restores the previous digest and verifies that it starts. A first release that fails is
   never activated, so no traffic was moved.
7. **Additive schema only.** One new table and index; the previous image still opens the database, so the existing
   image rollback stays valid.

### Flow

```
staged app (healthy) ──Promote──▶ preflight (11 checks) ──typed PROMOTE <project> <rev12>──▶ plan
  first:   preflight → deploy (provision, DNS, HTTPS, backups) → activate (go live)
  update:  preflight → upgrade (stop-first, same source, same upstream) → verify ─┬─ healthy → active
                                                                                   └─ unhealthy → revert → rolled back
  rollback (operator, typed ROLL BACK <project> TO <rev12>): preflight → upgrade to previous → verify
  no report / unknown result → needs review (lock held) → RESOLVED <project> + acknowledge the job
```

### Threat model and defences

| Threat | Defence |
| --- | --- |
| Promoting something that was never reviewed or staged | Preflight requires the latest staging deploy, update or rollback to have succeeded, the app to be active, the repository approval (`policy_digest`) to be unchanged, and the registered digest to match. |
| Another repository taking over an app's name (found by the security review, **M1**) | A package name is bound to the first source that registers it; a second source is refused. Every update must come from the same source repository (checked by the controller and again by the agent). |
| Staging users reaching production | Release instances never get the staging gate and refuse `gate`, `restore` and `clone` arguments; release networks are owned by the project and only Caddy may join them. |
| Taking a production hostname that belongs to someone else | Hostnames inside the staging namespace are refused; owned-DNS ledger and the existing domain checks apply. |
| Secrets in the controller | Runtime values are sealed to the production server's box key, bound to the provision job id. The controller stores only the ciphertext and the list of names. |
| Secrets in logs (**L1**) | Log redaction removes whole PEM blocks and bare token shapes (JWT, GitHub, Anthropic/OpenAI, Stripe, Slack, AWS) as well as keyword lines. |
| Env-file injection from restored metadata (**L2**) | The database password must be 32–128 hex characters; env names and values are checked before an env file is written. |
| Two controllers or a restart racing | Generation compare-and-set, unique lock, deterministic job ids, and only one SQLite writer at a time (nothing is enqueued inside a write transaction). |
| Viewers | Viewers see releases without forms; every action is operator-only, CSRF- and Origin-checked, and checked again by the executor. |

## 3. Preserved functionality

All 287 existing tests pass unchanged. Nothing was removed from the staging path, the four-file production Compose,
the controller identity, the backup gates, the image rollback, the GitHub App (read-only, installation tokens,
10-minute refresh, operator approval, blob pin, allowlists, digests, drift detection, revocation and audit), the
warm cream, sand and coral palette, the top-bar search, row quick actions, real tab pages, the strict CSP (no scripts, no inline
styles) or accessibility labelling. Generic update, rollback, update-from-repository and go-live routes now refuse a
production release and point to its Releases tab, so there is exactly one way to change one.

## 4. New functionality

- **Promote to production** on a staged repository application: target choice (new app or update an existing one
  from the same repository), server choice with measured capacity and a recommendation, short name, domain, size
  (half, standard, double limits), runtime values, an 11-point preflight checklist and a typed confirmation.
- **Production releases** list with a production capacity table, and a **release page** with steps, outcome,
  recovery instructions and the resolve form.
- **Production releases** section on the production app with the latest release and a typed rollback to the
  previous release (history of 20).
- Production limits fall back to the release's demo limits when a manifest has no production limits.
- `VLYNTRO_PRODUCTION_NAMESPACE` (optional) gives automatic production hostnames; unset, a customer domain is
  required.

## 5. Bugs and vulnerabilities fixed

| ID | Fix | Test |
| --- | --- | --- |
| M1 | Package-name ownership; same-source updates in controller and agent | `test_phase7_security` |
| L1 | Log redaction of PEM blocks and bare tokens | `test_phase7_security` |
| L2 | DB password and env-file validation | `test_phase7_security` |
| UI | Long checklist labels wrapped into a narrow column; production domains were labelled "Automatic staging"; full 40-character commits in the Version fact | screenshots |

The review's hardening suggestions (redirect validation, keyed journal chain, no-redirect webhook opener, Origin
check in basic-auth mode, SHA-pinned `uses:`, repo-scoped ephemeral runners, cross-checking agent free memory,
reserved volume names, registry regex, hiding operator emails from viewers) are listed in
[codex-review.md](codex-review.md) as follow-ups. None is exploitable as found.

## 6. Support matrix

| Profile | Staging (Phase 6) | Production release (Phase 7) |
| --- | --- | --- |
| Next.js (standalone output, generated Dockerfile) | Supported | Supported, stateless |
| Static site built with Vite (served by a small Node server) | Supported | Supported, stateless |
| Dockerfile only | Detected; not offered | Not offered |
| Remix, React Router (server), Astro, NestJS, Express, Fastify, Hono, Koa | Detected and named; not supported | Not supported |
| Django, FastAPI, Flask | Detected and named; not supported | Not supported |
| Application with PostgreSQL | Not for repository apps | **Refused by preflight**. The catalogue CRM path (operator-uploaded manifest) keeps its own PostgreSQL support and recovery gate. |
| Persistent volumes, workers, scheduled jobs | Not for repository apps | Refused by preflight |
| Pull-request previews | Not built | Not built |

## 7. Lifecycle, database, backups and efficiency

- **Lifecycle:** first release, update, automatic rollback, operator rollback, failed start, lost response
  (needs review), resolve, restart safety and stale writers are covered by tests. Logs, metrics and health use
  the existing app tabs.
- **Database:** not supported for repository releases; see the matrix.
- **Backups:** preflight requires off-host backups to be configured. A stateless release has no data, and its
  images are digest-pinned in GHCR. The controller's own state (`control.db`) is in Deploy's self-backup, and the
  5.13 rollout verified a restore of it from TITAN on December 8. The self-backup does not include `metrics.db`
  (known since 5.13). No new restore was run for Phase 7, because nothing on a server changed.
- **Resource use:** stop-first replacement never runs two copies, so memory does not double. A first release must fit
  in measured free memory minus existing reservations, with 10% headroom. Size choices are half, standard or
  double the manifest's limits. The controller adds one table, and pumping a release costs a few queries per tick.

### Runner profile for application releases

The live runner directory on the Mac Studio is not under version control, and other sessions edit it, so it was
not changed. A reviewable kit for an `app-release` profile is proposed in a separate draft pull request. The kit:
- pins buildx by checksum;
- uses QEMU 10.2.3;
- runs rootless Docker;
- adds a cleanup timer and `MemoryMax`;
- has a disk-size field;
- includes exact apply commands for the owner.

The stale runner docs are corrected there too.

## 8. Readiness and GO / NO-GO

| Profile | Decision | Why |
| --- | --- | --- |
| Deploy dashboard on `phase-5.17` | **GO (released)** | Promoted December 8 after staging and a rollback rehearsal; `phase-5.13` is the rollback target. |
| Phase 7 code | **Released without independent review** | 311 tests pass; the review in [codex-review.md](codex-review.md) is still open. |
| Production release of a stateless Next.js or Vite app | **NO-GO until** a production agent opts in and a first release is rehearsed on a disposable production server with a test domain. |
| Stateful apps (PostgreSQL, volumes, workers) from a repository | **NO-GO** | Refused by design until a data-aware release gate exists. |
| Other frameworks and previews | **NO-GO** | Not built. |
| Moving the named live applications | **NO-GO** | See [app-checklists.md](app-checklists.md); each needs its own owner-approved plan. |
