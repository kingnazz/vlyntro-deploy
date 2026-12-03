
# Native disposable installer slice (operator workstation only)

This is not a Deploy UI/controller job yet. It deliberately cannot execute from fleet registration or invite a customer.
The 0.2.1 unsigned pilot is only for synthetic data. Do not use this on any live/occupied server. No target has been
authorized or contacted by this change.

Prepare a dedicated, empty Ubuntu 24.04 or 26.04 x64 VPS, an already-approved DNS-only hostname that resolves solely
to it, separate SSH Ed25519 root and support keys, and the provider-console host key/fingerprint. Verify the provider
uses the normal root authorized_keys path and OpenSSH expiry-time support. The operator ACME contact is not an owner
invitation. Keep the provider console available for recovery. Do not use existing customer keys.

Supply a private local JSON plan with exactly these keys: address, hostname, version (0.2.1), sha256 (independently
approved outer pin), capacity_gb (decimal GB), management_ip (public IPv4 source), host_key (plain ssh-ed25519 public
key), host_fingerprint (independently confirmed SHA256 fingerprint), root_public, support_public (plain Ed25519 public
keys), expires (Unix seconds, within 30 minutes), acme_email (operator), intake_revision (positive integer).
Run python3 arcarchive_native_job.py plan.json to print the exact temporary provider authorized_keys line and approval
digest. Install only that restricted line on the disposable server from its provider console. Never paste private keys
into GitHub, chat, controller state, or intake.

After explicit approval of that exact plan and the disposable target, run the same command with --archive PATH,
--root-key PATH, --support-key PATH, --journal PATH (new <IPv4>.jsonl path on persistent private storage), and --approve
'INSTALL DISPOSABLE <digest>'. The local runner snapshots and checks the artifact, pins SSH with no user config or agent,
and writes a durable intent before connection. The remote removes its own exact temporary key before preflight,
rechecks clean-host facts after transfer, hashes and safely extracts the pinned artifact, invokes only install.sh with
a fixed synthetic local-auth configuration and no force, then sets up a forced-command support identity with no sudo.
Installer output stays in a root-only log. A distinct pinned support login must succeed, an alternate support command must fail, and the old root identity must receive an authentication denial. The runner also tests public-CA HTTPS and HSTS directly against the pinned IP and matches the returned discovery identity to the installed appliance. Free space must still cover the requested capacity plus 5 GiB after installation. Any uncertain outcome stays
needs review; do not delete the journal and rerun. Before any retry use provider console to verify key removal, target
state and the log; rebuild a disposable host if needed. Root key expiration is a fallback, not proof of removal.
The workstation keeps the private root key file; remove it after verified removal (or console cleanup).

Remaining gates: execute this runner on a real disposable VPS to prove its HTTPS/discovery and measured free-space checks, actual synthetic owner login and authorization denial, application-reported capacity, offsite backup plus independent restore, physical Windows x64 acceptance, signed customer release and invitation implementation. No invitation code or message is
created. ArcArchive local setup code issuance is still manual and must not be used for customer handoff until all
customer gates pass. Controller integration must add sealed keys, persisted revision/host/digest approval and job
dispatch fencing using the existing native intake, per-target state and scoped support lifecycle. Add tests on a real
disposable Ubuntu x64 VPS only after approval. No production changes or DNS writes.
