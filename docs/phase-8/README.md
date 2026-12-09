# Phase 8: repository applications with data

Status on **December 8, 2026**: implemented and tested on a branch. It is **not merged, not released and not
deployed**. No server, DNS, NAS, runner or live application was changed. Production runs `phase-5.17`, with
`phase-5.13` as its rollback target.

Phase 7 runs one stateless web process per repository application. Phase 8 adds what most real applications also
need, without giving the repository any new power over the server:

- a **PostgreSQL database**, pinned by Deploy;
- an explicit **migration** step;
- a **background worker**;
- **data volumes**;
- **runtime settings**.

Each update of an application with data is preceded by a recovery point that is proven to restore.

Related documents:

- [Codex review handoff](codex-review.md)
- [Framework profiles and support matrix](frameworks.md)
- [`vlyntro.json` reference](#3-vlyntrojson-reference)
- [Schema-change recovery](#5-when-an-update-goes-wrong)

## 1. Design decisions

1. **The repository declares its needs; Deploy chooses how to meet them.**
   - A repository adds `vlyntro.json` next to `package.json` in its application directory.
   - Deploy reads that file from GitHub at the exact reviewed commit, in the same review that checks the build run,
     the job, the runner and the artifact digest.
   - The approved release workflow does not change, so the workflow blob pin of every approved repository stays
     valid (no drift).
   - The file can only name a PostgreSQL **major version**. Deploy owns:
     - the image, pinned by digest: `postgres:16-alpine` or `postgres:17-alpine`;
     - the database name and user (`app`/`app`);
     - the generated password;
     - the limits (0.5 CPU, 512 MiB, 256 processes, scaled by the size choice);
     - the network: the project's internal network, never a published port.
   - The application receives `DATABASE_URL`.
2. **One reviewed shape, checked twice.**
   - `package.check_reviewed` defines everything a repository release may be:
     - one image;
     - a read-only `web` service with a `CMD` health check;
     - optionally, a read-only `worker` from the same image (never served, health check disabled, one per
       application, stopped while the release is staged);
     - at most four customer volumes, mounted under `/data`;
     - CPU, memory and process limits on every service;
     - if a database is declared: exactly one `migrate` job from the application's own image, with no extra
       environment, and `DATABASE_URL = {db.url}`.
   - The controller checks this when it reads a release. The **agent repeats the check** before it provisions or
     updates anything, so a forged manifest is refused on the server too.
3. **Updates never lose data structure.**
   - `package.compatible` refuses an update or rollback that would:
     - drop the database;
     - change its PostgreSQL major version (a major upgrade needs a dump and restore, which Deploy does not
       automate);
     - orphan a data volume.
   - It is checked in three places: by the controller before staging an update, by the release preflight, and by
     the agent.
4. **Protect, then migrate.** A production update of a release with a database or volumes is a new plan kind,
   `update-data`:

   ```
   preflight → protect → upgrade → verify
   ```

   - **protect** takes an off-host recovery point (`backup-offsite`, kind `pre-migration`), then restores it into
     an isolated, network-less container and checks it (`restore-test`). If either fails, the plan stops with
     *Nothing was changed* and the current release keeps running.
   - **upgrade** is the agent's stop-first upgrade. Because the job carries repository credentials, the agent takes
     **its own** recovery point just before it stops the old release. That point is recorded on the plan, and in
     `instances.spec.release_points[revision]` once the release is live. The agent then runs the migration with
     the new image (limited, one-off, `linux/amd64`) and starts the new release.
   - **verify** runs up to 10 HTTPS and health checks from the server.
5. **No automatic rollback after a migration.**
   - Phase 7 rolls a failed stateless update back automatically, and it still does for releases without a database.
   - With a database, an older image may not run on the migrated schema, and restoring the data loses whatever
     was written since.
   - So the plan ends **failed**, keeps running the new release, and names three choices (see section 5).
6. **Credentials can be rotated.**
   - *Rotate the database credentials* (typed `ROTATE <project>`) runs the agent's existing `configure` action with
     `rotate_database`. There is no new agent action and no policy change, and it is protected by a recovery point
     like any `configure`.
   - The agent changes the role's password inside the database container, rewrites `DATABASE_URL` and restarts.
   - If the application does not come back, it puts the previous password back. If that also fails, it reports an
     unknown outcome (**needs review**).
   - The password reaches `psql` only on stdin and through its environment (`\getenv`). It is never a command-line
     argument on the host or in the container, and never part of the SQL text.

## 2. What changed

| Area | Change |
| --- | --- |
| `appspec.py` (new) | Parses and bounds `vlyntro.json` (16 KiB, strict keys, no braces or control characters in commands) and applies it to the release manifest. |
| `package.py` | Pinned PostgreSQL images, `check_reviewed`, `compatible`, limits for the database and one-off jobs, `platform` on jobs. |
| `repositories.py` | Reads `vlyntro.json` at the reviewed commit (absent means stateless) and checks the combined manifest. |
| `instances.py` (agent) | Checks the reviewed shape on provision and upgrade. A repository migration succeeds by its exit status. Resource overrides gain defaults for a newly added worker or database. Database credential rotation with revert. |
| `releases.py` | `update-data` and `rollback-restore` plans, the `data` preflight check, the `protect` and `restore` steps, no automatic revert after a migration, recovery points remembered per release, rollback modes. |
| `applications.py` | `app-db-rotate` route. The review and the app view show the data shape. A staging update must be compatible. |
| `release_kit.py` | Detects PostgreSQL clients (Prisma, Drizzle, Kysely, Knex, Sequelize, TypeORM, node-postgres, Postgres.js, Neon, Vercel Postgres) and `DATABASE_URL`. It asks for `vlyntro.json` when they are present and validates one that exists. Other databases (MongoDB, MySQL, SQLite, Redis) get a note: host them elsewhere. |
| Pages | The review lists data, migration and worker. The promote page shows data, migration and strategy. The application page gets a **Data** section with credential rotation. Rollback offers *keep data* or *restore*. |
| Logs | An application with a worker or a database gets **Web logs**, **Worker logs** and **Database logs**. The controller accepts only a service the agent reports for that project, and the agent checks its own local rule again (`runtime.service_logs`). |
| `ops/verify-operations.py` | A real-Docker check: the agent's rendered project on the pinned PostgreSQL 17 image. From a separate container on the project's private network, a wrong password is refused; after rotation the new password logs in and the old one is refused. |

There is no new table and no schema migration: everything is in existing columns (`instances.spec`,
`production_releases.steps`). The previous image still opens the database, so the `phase-5.17` → `phase-5.13`
image rollback stays valid.

## 3. `vlyntro.json` reference

```json
{
  "schema": "vlyntro.app/v1",
  "database": {"engine": "postgres", "version": "17"},
  "migrate": {"command": ["node", "scripts/migrate.mjs"], "timeout": 600},
  "worker": {"command": ["node", "worker.mjs"]},
  "volumes": {"uploads": "/data/uploads"},
  "env": {"SMTP_URL": {"label": "SMTP server", "required": true, "secret": true}}
}
```

| Key | Rules |
| --- | --- |
| `schema` | Must be `vlyntro.app/v1`. |
| `database` | `engine` must be `postgres`; `version` must be `16` or `17`. Requires `migrate`. |
| `migrate` | Requires `database`. `command` is a list of 1–32 arguments, each up to 512 characters, with no `{}` and no control characters. `timeout` is 10–3600 s (default 600). Runs from the application's own image, with the release's environment including `DATABASE_URL`. It **must succeed when there is nothing to migrate**. |
| `worker` | `command`, as above. Same image, read-only, same limits as `web`, never served, one per application, started only once the release is live. |
| `volumes` | Up to 4 lowercase names, each mounted at `/data` or below. Paths may not overlap. `database` and `vlyntro-transfer` are reserved. Backed up with the database; never removed by an update, rollback or archive. |
| `env` | Names of settings the operator supplies after deployment. Values never come from the repository. These names are refused: reserved names, `DATABASE_URL`, and the `NEXT_PUBLIC_`/`VITE_` prefixes (those are built into the browser bundle). `label` is plain text; `required` and `secret` are booleans (`secret` defaults to true). |

Requirements on the application image:

- **`/health` must answer without the database.** The release template's CI check starts the image with
  `--network none`. Deploy's own health check covers HTTPS and the process; use a separate readiness path if you
  want one that checks the database.
- **Create every `/data/...` directory in the Dockerfile, owned by the application user.** The root file system is
  read-only. A named volume copies the directory's ownership the first time it is mounted.
- A static (Vite) site cannot declare a database, worker, volumes or runtime settings.

## 4. Flows

```
review   GitHub run + artifact + vlyntro.json at the same commit ─▶ check_reviewed ─▶ "Data: PostgreSQL 17, 1 data volume and a background worker"
staging  provision (gate, empty database) · update: compatible() at controller and agent, protected by the agent's pre-deploy point
first    preflight (data: server has off-host backups) → deploy (empty database, backed up from the first hour) → activate
update   preflight → protect (backup → isolated restore test) → upgrade (agent point → stop → migrate → start) → verify
             healthy   → active, release_points[new] = agent point
             unhealthy → failed: fix forward | ROLL BACK p TO r KEEPING DATA | ROLL BACK p TO r AND RESTORE <point>
rollback (keep data)  preflight → upgrade to previous image (no migration) → verify
rollback (restore)    preflight → upgrade to previous image → restore-offsite of release_points[current] (agent takes a
                      pre-restore point first; leaves the app staged) → activate (go-live) → verify
rotate   ROTATE p → configure{rotate_database} (agent point) → ALTER ROLE → new DATABASE_URL → restart; revert on failure
```

Production never receives staging data. A first release starts with an empty database.

## 5. When an update goes wrong

| What happened | State | What to do |
| --- | --- | --- |
| The pre-release backup or restore test failed | `failed`; *Nothing was changed* | Fix the backup (Backups page), then promote again. |
| The upgrade failed before the migration | `rolled back` by the agent's recovery gate, verified | Fix the release; nothing to restore. |
| The upgrade failed during or after the migration, or did not report | `needs review`; the lock is held; the agent may block the project | Check the server and the migration's logs. The plan names the recovery point taken before the release. Record `RESOLVED <project>`, then choose one of the three options below. |
| The new release is unhealthy after its migration | `failed`; the new release keeps running | Choose one of the three options below. |

The three options:

1. **Fix forward.** Release a new commit that works with the migrated schema. This keeps all data.
2. **Roll back keeping the data.** Type `ROLL BACK <project> TO <rev12> KEEPING DATA`. The previous image runs on the
   current data. Only safe when the migration was backward-compatible (additive).
3. **Roll back and restore.** Type `ROLL BACK <project> TO <rev12> AND RESTORE <point8>`.
   - The previous image runs with the data as it was just before the failed release.
   - **Changes made since that point are lost.** The agent takes a pre-restore point first, so this step can itself
     be undone from the Backups page.
   - This option needs the `restore-offsite` action in the server's local policy, and the recovery point must still
     exist.

Write migrations in the **expand, then contract** style: add columns and tables in one release, and remove them in a
later one. Then option 2 is always available.

## 6. Threat model additions

| Threat | Defence |
| --- | --- |
| A repository choosing a database image, a privileged service, a host port or a second image | The file can only name a major version; `check_reviewed` fixes the whole shape and the agent repeats it. |
| Command injection through `vlyntro.json` | Commands are argument lists, never shell strings. No braces (no placeholder expansion), no control characters, bounded length; Compose receives them as JSON arrays. |
| The repository reading the database password | Generated on the server, stored in `generated.json` (0600), given only as `DATABASE_URL` to the app's own containers. |
| An update dropping data | `compatible()` in controller, preflight and agent; volumes and the database are never removed by updates, rollbacks or archives. |
| A migration with no way back | A recovery point proven to restore before the release, the agent's own point at the moment of the stop, and no automatic downgrade over a migrated schema. |
| Credential rotation leaving the app without a working password | The previous password is put back on failure; if that also fails, the outcome is reported as unknown (`needs review`). |
| Password exposure during rotation | stdin plus `\getenv`, never argv; nothing is logged; the job result carries no secret. |
| Unlimited new services after an update | Missing services get package defaults in `compose.resources.yaml`; the operator's own limits are kept. |
| Viewers | All new forms are operator-only, CSRF- and Origin-checked, and checked again by the executor. |

## 7. Verification

| Check | Result |
| --- | --- |
| Unit, integration and fault tests (`python -m unittest`) | **358 tests, OK**: 317 before this phase, 41 new in `test_phase8.py`, plus release-kit cases. Covers parse refusals, reviewed-shape tampering, compatibility, rendering (private database, job limits, worker stopped while staged), agent refusals, rotation and revert, review → stage → promote → protect → upgrade → verify, failed restore test, unhealthy after migration with no revert, both rollback modes, and the restore-rollback guards. |
| Rotation SQL quoting | Checked locally against a stub `psql` with hostile characters. |
| Real PostgreSQL | `ops/verify-operations.py`, Mac Studio Verify workflow: the pinned PostgreSQL 17 service from the agent's own rendering, with password rotation proven from a separate client container over the private network (the image trusts 127.0.0.1 inside its own container, so a login from there proves nothing). |
| Not exercised | A real production agent with a real application. Migrations, worker and volumes are tested with the real agent code and fake container actions, as in Phase 7. The first real run should be a disposable-server rehearsal, which needs the owner's approval. |

## 8. GO / NO-GO

| Profile | Decision |
| --- | --- |
| Phase 8 code for review | **GO**: draft pull request. |
| Stateful repository application in production | **NO-GO until** this is merged and released, the production agent's policy has a `backup` section and `restore-offsite`, the application has a backup repository, and a first update with a migration has been rehearsed on a disposable server with a test application. |
| PostgreSQL major upgrades | **NO-GO**: refused; needs a dump and restore plan. |
| Other databases (MySQL, MongoDB, Redis) | Not run by Deploy; external, as runtime settings. |
