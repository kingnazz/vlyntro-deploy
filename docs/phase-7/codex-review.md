# Codex review handoff: Phase 7 production releases

Please review adversarially. The author's tests pass, which is not the same as the design being right. Report findings
with a file, a line, and a concrete failure scenario.

## Scope

New: `releases.py` (723 lines, the engine), `pages_releases.py` (pages), `test_releases.py`,
`test_phase7_security.py`. Changed: `package.py`, `instances.py`, `agent.py`, `fleet.py` (the `repository_release`
instance flag and agent capability), `applications.py` (production provision branch, health rules, `released()`
guard), `lifecycle.py` (package-name ownership), `runtime.py` (log redaction), `schema.py` (one additive table),
`console.py`, `pages.py`, `pages_apps.py`, `style.css`, `compose.fleet.yaml`, `ops/preview.py` (synthetic data).

## Where the risk is

1. **The release state machine** (`releases.advance*`, `finish`, `remember`): can any path move traffic, or
   report "active" or "rolled back", without the agent having confirmed it? Does every unknown outcome end in
   **needs review** with the lock kept?
2. **Fencing:** `save()` compares and sets `generation`; job ids are `sha256(plan:key:attempt)[:32]`; `ensure_job`
   adopts an existing job. Look for a window where two pumps, or a pump racing an operator action, enqueue two jobs
   or lose a write. Nothing may be enqueued inside a write transaction (SQLite single writer).
3. **Automatic revert:** after a failed verify, the update reverts to `plan.previous`. Check that `previous` is
   always the digest that was actually running, including after an operator rollback and after a "needs review"
   that was resolved.
4. **Agent boundary:** `instances.provision` and `instances.upgrade` must refuse release instances without the
   policy opt-in and Caddy. They must also refuse gate, restore and clone arguments, a changed upstream, and a
   different source repository. The controller check is not enough by itself; the agent must refuse too.
5. **Secrets:** runtime values are sealed to the production server's box key with the provision job id. Check
   that no plaintext reaches `spec`, the audit log, the journal, the flash message or the redirect (`env.` is in
   `SECRET_FIELDS`).
6. **Name ownership (M1 fix):** `lifecycle.register_template` and `source_of()`. Check operator uploads versus
   repository sources, and re-registration after an app is removed.
7. **Generic routes:** update, rollback, update-from-repository and go-live must refuse production releases
   (`released()`), and `check_health` must still work.
8. **Preflight completeness:** staging verified, approval digest, release digest, stateless, server (production,
   online, capability, not in maintenance, address), policy prefix and registry, capacity, backups, domains,
   exclusivity, variables.

## How to test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest              # expect 311 tests, OK
.venv/bin/python -m unittest test_releases test_phase7_security -v
.venv/bin/python ops/preview.py --port 8097   # synthetic data; /applications/releases and /applications/5a7e0c11b2d3e4f6/promote
```

## Follow-ups from the security review (not fixed here; none exploitable as found)

- Validate redirect targets in `console.destination` before building `Location`.
- Key or anchor the journal hash chain externally.
- Use a no-redirect opener for the backup registrar, and limit `webhook_url` to public hosts.
- Add an Origin check in basic-auth mode, and bind its CSRF to more than the constant `'local'`.
- Require SHA-pinned `uses:` and a single build job in approved workflows that were not generated.
- Require repo-scoped, ephemeral self-hosted runners.
- Cross-check agent-reported free memory against the controller's own placements.
- Reserve the `database` and `vlyntro-transfer` volume names, and require a trailing slash in the registry regex.
- Hide `migrations.actor` from viewers.
- Document that the agent user is in the `docker` group, which makes it root-equivalent.

## Known limits

- Stateless web releases only (Next.js, Vite static). Stateful releases are refused by preflight.
- No pull-request previews.
- Not exercised against a real production agent: tests use the real agent code with fake container actions.
  The first real run is the disposable-server rehearsal in [rollout.md](rollout.md).
