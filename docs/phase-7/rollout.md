# Phase 7 rollout and rollback

Step 1 ran on December 8, 2026: production runs `phase-5.17` (see the release record in
[HANDOFF.md](../../HANDOFF.md#release-record-phase-517)). Steps 2 to 4 have not run. Each step that touches a server, DNS, Cloudflare or the NAS needs the owner's explicit
approval at the time, and only the owner signs in to Cloudflare Access. Use the Phase 6 procedure in
[HANDOFF.md](../../HANDOFF.md) for the release itself; this page adds what is specific to Phase 7.

## 0. Before you start

1. Independent review of the platform pull request ([codex-review.md](codex-review.md)), then owner approval to
   merge. Nothing is merged by this branch.
2. **Verify** green on the merge commit on `vlyntro-deploy-mac-studio`, and **Build Linux AMD64 images** green on the
   same commit. The version is `phase-5.<run number>`; take both digests from the build run, as in HANDOFF step 0.
3. The release also carries [#20](https://github.com/kingnazz/vlyntro-deploy/pull/20), which is merged but not yet
   deployed. Its acceptance (Connect GitHub pages) is part of this release's walk-through.

## 1. Release the dashboard (the HANDOFF procedure, with these differences)

| Item | Phase 7 |
| --- | --- |
| Schema | Additive: table `production_releases` and index `production_release_state`. The previous image (`phase-5.13`) opens the migrated database, so the image rollback stays valid. |
| Compose | `compose.fleet.yaml` gains `VLYNTRO_PRODUCTION_NAMESPACE`, empty by default (no automatic production hostnames). No other Compose change. |
| Feature switch | Production releases do nothing until an agent's policy opts in (step 3). After the switch, the dashboard shows the new pages, but no server is eligible. |
| Rollback pair | `switch.sh promote` saves a new pair only when none exists. Before promoting, move the current `/etc/vlyntro-deploy/phase5/phase6-rollback` aside (it names `phase-5.5`), so the new pair records `phase-5.13` as the rollback target. |
| Rollout lock | `/etc/vlyntro-deploy/phase5/.phase6-rollout.lock` is the `flock` file `switch.sh` opens on every run. It is always empty; leave it in place. |
| Off-host backup | Take a fresh controller recovery point on TITAN before staging, as for 5.13. TITAN's configuration, retention and schedules are not changed. |

Then follow HANDOFF: `stage.sh restore`, `stage.sh up`, `stage.sh check`, `stage.sh rollback` rehearsal, `switch.sh check`,
owner approval, `switch.sh promote`, the probe diff (only the four Deploy services may change) and the 15-minute operator and
viewer acceptance:

- **Applications → Production releases** opens and shows an empty list with the production capacity table.
- A staged repository app shows **Promote to production**. Its preflight lists the production servers and refuses
  with *does not accept reviewed releases* (no agent has opted in yet). Do not promote anything.
- The demo `demo-automotive` (automotive.vlyntro.com) and every CRM are unchanged in the probe diff.

### Roll back the dashboard

```bash
ops/rollout/switch.sh rollback    # restores the saved phase-5.13 pair; the additive table is ignored by 5.13
```

A production release created under Phase 7 keeps running after a dashboard rollback: the agents own the containers.
`phase-5.13` does not show the Releases pages, and its generic update routes do not know about the release lock, so
do not change a production release with 5.13 running. Promote Phase 7 again first.

## 2. Rehearse on a disposable production server (owner approval)

Before any customer application, rehearse on a server whose only purpose is this test, with a test domain the owner controls:

1. Enrol the server with the `production` environment (existing onboarding). No paid server is bought by Deploy;
   the owner provides one.
2. Opt in its agent (step 3).
3. Connect a small public test repository built from the release template, let it stage, then **Promote to
   production** as a new application with the test domain. Record: preflight, the deploy, DNS, HTTPS and backup steps,
   activation, public `200`.
4. Push a commit whose health check fails, promote it as an **update**, and confirm the automatic rollback
   ("Rolled back", previous digest running).
5. Promote a healthy commit, then use **Roll back** with the typed phrase.
6. Remove the test application and server through the existing flows.

## 3. Opt a production agent in

On the production server, in the agent's policy file (`/etc/vlyntro/agent-policy.json` for servers enrolled with the
onboarding script):

```json
{
  "packages": {
    "root": "/srv/vlyntro/projects",
    "prefixes": ["app-"],
    "registries": ["ghcr.io/kingnazz/"],
    "caddy": {"container": "existing Caddy container", "sites": "/existing/sites/directory"},
    "repository_release": true
  }
}
```

Keep the existing keys; only add `repository_release` and, if missing, the `app-` prefix and the registry.
`packages.caddy` is required: the agent refuses `repository_release: true` without it. Restart the
agent. Its next report advertises `repository_release`, and the server then appears as eligible in preflight.
Turning it off is the same edit with `false`. Running releases keep running, but no new promotion or update is
accepted.

`vlyntro-core-01` also runs the production CRMs and the AutoConnect demo. Opting it in needs a separate owner
decision; the recommended pattern is a separate production server for customer web applications.

## 4. Automatic production hostnames (optional)

Set `VLYNTRO_PRODUCTION_NAMESPACE` in the protected env file (for example `sites.vlyntro.com`) only after a
Cloudflare zone and DNS policy for it are approved. Left empty, every production release needs a customer domain,
which preflight checks from the server before HTTPS.
