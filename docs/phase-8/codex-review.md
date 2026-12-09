# Codex review handoff: Phase 8 stateful repository applications

Please review adversarially. Report each finding with a file, a line and a concrete failure scenario. Read
[README.md](README.md) first for the design.

## Scope

New files:

- `appspec.py`
- `test_phase8.py`
- `docs/phase-8/`

Changed files:

- `package.py`
- `repositories.py`
- `instances.py` (agent)
- `resources.py`
- `releases.py`
- `applications.py`
- `console.py`
- `release_kit.py`
- `pages_apps.py`
- `pages_releases.py`
- `ops/verify-operations.py`
- `test_releases.py`: one check key renamed, `stateless` → `data`
- `test_release_kit.py`

## Where the risk is

1. **The reviewed shape** (`package.check_reviewed`).
   - Is there any manifest that passes it and still gets one of these: a second image, a published port, a
     privileged or writable service, a mount outside `/data`, an unpinned database, or a job with its own
     environment?
   - The agent calls it on provision and upgrade. Is there another agent path that runs a repository manifest
     without it? Check `configure`, `resources`, `go-live`, `resume` and the restore paths.
2. **`appspec.parse`**: bounds, key strictness, command arguments, volume path normalisation (`..`, overlaps), and
   env names (reserved names, `DATABASE_URL`, build-time prefixes).
3. **`compatible()`**: is it called on every path that changes a running repository application's manifest? Check:
   - the staging update (controller and agent);
   - the production update (preflight and agent);
   - the rollback (controller and agent).
4. **The `protect` step** (`releases.advance_protect`).
   - It must never reach `upgrade` unless both are true:
     - a backup row with the reported snapshot exists;
     - a `restore_tests` row for **this** job says `passed`.
   - The step uses attempt 0 for the backup and attempt 1 for the restore test, so job ids are distinct. Check
     restart adoption between the two.
5. **No automatic revert after a migration** (`advance_verify`): the decision reads the **new** revision's manifest.
   Check an update that *adds* a database to a stateless app.
6. **The `rollback-restore` plan.**
   - The plan carries `kind: 'rollback'` and differs only in its steps. Check every place that branches on `kind`.
   - `advance_activate` skips when the instance is already active. Can a restore that did not leave it staged
     skip activation wrongly?
7. **Rotation** (`instances.rotate_database`, `ROTATE_SCRIPT`).
   - Quoting: the password is on stdin; psql gets it from the environment through `\getenv`.
   - Revert behaviour when `start` fails.
   - `OutcomeUnknown` when the revert fails.
   - The controller route refuses while a release plan holds the lock.
8. **Resource overrides** (`render_files`, `resources.parse_rendered`): an operator's existing limits must never
   be replaced; new services must never run unlimited.

## How to test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest                      # expect 358 tests, OK
.venv/bin/python -m unittest test_phase8 -v
```

The real-PostgreSQL rotation check runs in the Mac Studio Verify workflow (`operations` job,
`ops/verify-operations.py`).

## Known limits

- A failed migration reports only that the Docker command failed. Its output is not kept (the job container is
  removed), and job details are visible to viewers, so showing it needs an operator-only result field first.
- Resource charts add up all of an application's containers; there is no per-service breakdown yet.

- No PostgreSQL major-version upgrade path; it is refused.
- No scheduled jobs (cron) yet; a worker can schedule its own work.
- `vlyntro.json` is read from the application directory only, not from the repository root of a monorepo.
- Release-kit detection reads top-level files only (an existing limitation).
- Not exercised against a real production agent with a real application. That needs a disposable-server
  rehearsal, and that needs the owner's approval.
