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
