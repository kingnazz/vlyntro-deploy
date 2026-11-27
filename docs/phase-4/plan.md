# Phase 4 plan: backup and disaster recovery

Builds on Phase 3. Design detail and the ArcSales requirements are in the
[Synology integration specification](synology-integration-spec.md). Nothing here touches the real NAS,
a production server or DNS; everything is exercised on disposable containers with synthetic data.

## Verified behaviour this design relies on

Tested against `restic/rest-server:0.14.0` and `restic/restic:0.18.1` on 2026-11-27:

| Behaviour | Result |
| --- | --- |
| `--private-repos`: user A opening user B's repository | 401 |
| `--append-only`: `restic forget <id>` with customer credentials | refused, snapshot kept |
| Raw HTTP `DELETE` or overwrite of a snapshot or the config with customer credentials | 403 |
| Customer credentials on the maintenance listener (separate htpasswd) | 401 |
| Maintenance credentials: `forget <id>` | removed |
| htpasswd changed in place | reloaded at once |
| htpasswd replaced by rename (atomic write) | **not** reloaded until `SIGHUP`; after `SIGHUP` the watcher follows the new file |
| `{SHA}` and bcrypt hashes | both accepted |

Consequence: the NAS-side registrar runs in the same container as rest-server, supervises it, replaces
the user file atomically and sends `SIGHUP`. A separate container could not signal it without the Docker
socket.

## Components

| Component | Where | Role |
| --- | --- | --- |
| `backup_registrar.py` and `ops/synology/` image and compose project | NAS (Container Manager) | Runs the append-only and maintenance rest-server listeners. Accepts controller-signed requests to add, rotate or disable a repository user (never to delete data) and reports usage. |
| `backups.py` | Controller | Settings and destinations, per-repository credentials with key escrow, policies and schedules, recovery points, retention by explicit snapshot IDs, maintenance, restore-test scheduling, storage monitoring, secondary copy, controller self-backup, recovery onto a new server, notifications. |
| `backup_agent.py` | Agent | `backup`, `restore` and `restore-test` actions for packaged instances. Restic runs in a pinned container with volumes mounted read-only. Credentials arrive sealed per job and are never stored on the server. |
| `notify.py` | Controller | Signed webhook notifications for failures, overdue backups, failed restore tests, unexpected snapshots and storage thresholds. |
| `pages.py` | Console | Backups overview, recovery points per instance, manual backup, restore and restore-test controls, settings. |
| `ops/verify-backups.py` | CI | End-to-end acceptance on disposable infrastructure, including the isolation attacks. |

## Delivery order

1. NAS registrar and image, with tests of signing, replay protection and user management.
2. Controller repositories, policies, scheduling, recovery points and retention.
3. Agent backup, restore and restore-test actions, plus pre-deployment and pre-migration recovery points.
4. Recovery onto a new server, controller self-backup and restore, secondary S3 copy.
5. Monitoring and notifications, then the console.
6. Acceptance test in CI, Synology runbook, security review and DR runbook.
