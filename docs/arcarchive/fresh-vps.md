# ArcArchive fresh-VPS preflight

ArcArchive is a standalone native appliance for one organization per Ubuntu x86_64 VPS. Its package manages
systemd, host Caddy, storage and an nftables table. Do not register it as a CRM Compose package or run the
normal Deploy Docker/Caddy/UFW bootstrap on the target. A fresh ArcArchive installation is not an upgrade,
and must stop if it finds an existing archive, application, or listener on 80/443.

## What works now

A Deploy Operator can open **Servers → Add a server → Connect a server you already have**, select
**ArcArchive appliance (register only)** and **Isolated test**, and enter the fresh VPS's public IPv4 address.
Deploy reserves that address apart from other registry entries and records the attachment as **Registered only**.
It does not connect, issue keys or verify the server. Standard Compose onboarding, agent enrollment, and
provider power controls cannot act on the native attachment. Existing server registrations remain Compose.

The read-only CLI checks an operator-pinned release tarball digest, validates the archive layout and exact inner
checksum coverage without extracting or running it, then evaluates host observations against prerequisites.
A passing result says **isolated rehearsal preflight passed**, never **installed** or **customer ready**.

Run it on a trusted operator workstation, with the artifact and pinned SHA-256 obtained independently from an
approved release record. Do not use a checksum calculated from an unknown downloaded file as its own trust pin.
For a disposable rehearsal, use the unsigned 0.2.1 candidate and synthetic data only. The tool does not verify
publisher signatures or assert that its input facts are authoritative.

```sh
python3 arcarchive.py ./arcarchive-appliance-0.2.1-linux-x64.tar.gz \
    --version 0.2.1 --sha256 "$APPROVED_TARBALL_SHA256" --host-facts ./observed-host-facts.json
```

Facts: `ubuntu_version` ("24.04" or "26.04"), `architecture` ("x86_64"), integer `memory_bytes`,
`available_bytes` on the intended data mount, `capacity_bytes`, literal `public_address`, all relevant
A and AAAA results in `dns_addresses`, integer `listening_ports`, and booleans `existing_application`,
`existing_archive_data`, `dedicated`, `host_key_verified`. Verify the provider-console SSH fingerprint
against the directly connected host and independently confirm the VPS is empty and dedicated before recording
the last two facts. Unknown facts are not a pass. The hostname must resolve only to the exact public address
associated with the verified host. Multi-address/dual-stack mode is intentionally not accepted by this slice.

## What the authenticated Deploy integration must add

1. Complete native onboarding from the registered ArcArchive VPS. Reuse per-host one-time-key generation,
   independent host-key confirmation, audit, and typed job approval through native-specific routes.
   Bind approval to the exact customer/host, DNS name, pinned artifact digest and preflight result.
2. A distinct ArcArchive bootstrap job, not the existing Compose bootstrap: no arbitrary commands, references or
   URLs. Allow only immutable, approved release IDs resolved through the controller's own artifact catalog.
   Collect host facts directly over pinned SSH and recheck freshness/existing data immediately before an install
   job. A controller read-only preflight may not issue or extract secrets. Remove the one-time key and verify
   removal on all outcomes, including interruptions. Do not silently retry an uncertain install.
3. Invoke the verified vendor installer once using a render-only allowlisted configuration, no shell interpolation
   of user values, no `--force` and no production credentials in logs. Keep install fencing and partial-state
   recovery separate from the existing Compose recovery paths. Add a fixed read-only status probe for deployed
   version, HTTPS, identity and storage. A failed install never reboots, removes data, or modifies another host.
4. Separate statuses for **installed / test ready** and **customer ready**. Customer readiness must require
   authenticating a real approved user end to end, physical Windows acceptance, signed installer/update feed,
   and a tested independent restore from real immutable backup storage. An API success or green CI is
   insufficient. Test the entire dashboard flow against a disposable Ubuntu x86_64 VPS before customer use.

This phase records an isolated attachment intent in Deploy without connecting to or modifying the VPS,
provisioning infrastructure, or touching the working lab.

### Implementation points for the next PR

- Carry the registered native host mode into a new native-specific onboarding record/route. Do not use the
  now-fenced standard `onboarding.begin`, `scan` and `trust` routes on native targets; reuse their primitives
  after binding the pin to the registered address and port. Reject ArcArchive operations on previously
  enrolled Compose hosts. Recheck mode, identity, owner and target before executing a job.
- Put the Operator entry on `console.page`'s registered server detail and `pages.onboarding_panel`;
  use bounded `console.FORMS` and `app.Handler.fleet_post` (Cloudflare Access, Origin, CSRF and Operator role).
  Register controller-only routes/jobs through `onboarding.install`; the queue path is
  `executor.Executor.handle` → `review` → `Store.confirm` → `run_job`, including a fresh authorization check.
  The read-only preflight still needs a fixed host observation command via the independently verified pin,
  and a controller-managed release record binding the expected SHA to an immutable private release asset.
  Neither the provider catalog nor the Compose image manifest catalog stores native appliance artifacts.
- Extend `test_console.py` for Viewer rejection and Operator/CSRF forms, `test_provisioning.py` for host pinning
  and key cleanup, and add an end-to-end path on a dedicated disposable Ubuntu x86_64 VPS. The Mac Studio ARM64
  CI can run Python/contract checks, but cannot stand in for native x86_64 appliance or Windows acceptance.

## Operator intake and handoff

The native attachment detail page now lets an Operator save a planned company, customer administrator
email, archive DNS hostname, intended local or Microsoft Entra sign-in, contracted capacity, and ordered
disk, CPU, RAM and Ubuntu version. Ordered values are planning facts, not measured VPS facts or proof of
ownership, freshness, disk headroom, DNS resolution, or login. Use decimal GB for capacity and disk
(1 TB = 1,000 GB; a future job can render an exact integer such as `15000GB` for `ARC_CAPACITY`);
RAM is recorded separately in GiB. Updates are versioned, preserve the **Registered only** state, and
never trigger jobs. Viewer pages only show a generic setup-details indicator, not customer details.
Do not enter passwords, private keys, bootstrap credentials, recovery codes or tokens in intake.

The intended flow is: buy the VPS manually → save the operator intake → independently verify DNS and the
SSH host fingerprint → approve a time-limited root job to run bounded approved OS security updates and
the fixed appliance installer from a signed, pinned artifact → verify trusted HTTPS, actual capacity and
headroom, authorized access, and offsite backup and recovery → invite the verified owner once.

A future native job should render the reviewed settings for the existing idempotent `install.sh` phases,
not expose shell or per-customer commands. Bind consent to the intake revision, verified VPS identity,
DNS target, artifact digest and exact operation. Root access must expire with the one-time bootstrap and
its removal must be verified. At steady state, separate scoped operator identities handle routine support,
with audited, time-limited elevation where needed. A permanent shared root key is not a support model.
The central fleet should show availability, running revision, capacity/usage and backup protection,
with audit-logged, per-appliance support actions. Customer branding, accounts and content belong to the
appliance; fleet access must not reveal archive data by default.

There is no invitation implementation in this PR. The 0.2.1 pilot supports local enrollment through
`local-setup --email` using a separately entered one-time code, not an emailed magic link. A new
invite flow must verify the intended recipient and readiness first, be idempotent with an expiring
single-use invitation, and never place raw codes or tokens in intake, fleet records or logs.
Microsoft Entra setup and verified sign-in are separate from local-account activation.
