# Hosting VlyntroBot (bot.vlyntro.com) on Deploy

Reviewed December 4, 2026 against [Vlyntro/VlyntroBot PR #9](https://github.com/Vlyntro/VlyntroBot/pull/9) at
`389e2ce5`. Read only: nothing in that repository was changed and nothing was deployed. The site is an Astro front end
and a Hono server (`apps/bot-site`) with SQLite (`node:sqlite`, WAL mode), invite-only accounts, private installer
downloads and the signed desktop update feed, all on one `/data` volume.

## Requirement check

| Requirement | Deploy today | Evidence |
| --- | --- | --- |
| Package | `apps/bot-site/vlyntro-package.json` passes Deploy's own `package.validate` unchanged. | Run against Deploy at `ee840318`. |
| Persistent database and installers | One `data` volume, class `customer`, mounted at `/data`; kept across updates, archive and restore. | Package contract; backup acceptance. |
| Secrets | Accounts, sessions and tokens are created inside the app and stored hashed on `/data`. The only operator value is `RELEASE_PUBLIC_KEY` (public, not secret). The admin login comes from Deploy's `create-login` job. | `server/config.ts`, `server/secrets.ts`. |
| HTTPS | Caddy with a public certificate for `bot.vlyntro.com`, HSTS. `PUBLIC_URL` must be `https` (the app refuses otherwise). | Phase 5 application acceptance. |
| Large downloads | A 300 MiB installer passed byte-identical through Deploy's rendered production site configuration (`encode zstd gzip` does not touch `application/octet-stream`; full `Content-Length` kept). | Test below. |
| Range requests | Single range `206` with exact bytes, multiple ranges `206 multipart/byteranges`, through the same configuration. | Test below. |
| Release uploads | 32 MiB pieces (`MAX_UPLOAD_PIECE_BYTES`), under Cloudflare's 100 MB request limit. | `server/releases.ts`. |
| Backups | **Not application-consistent while the app runs.** Use the procedure below. | Test below. |
| Image registry | Needs `ghcr.io/vlyntro/` allowed and a read-only registry login on the server. | Setup below. |
| Permanent deletion | Deferred to a separate PR. **Archive** (stop, keep data, paused notice) is the supported removal for now. | Owner decision, December 4. |

## 1. SQLite: application-consistent backup and restore

### Why a running backup is not enough

Deploy backs up a package's volumes with `restic` while the application runs. For a SQLite database in WAL mode
that copy can be torn: `site.db` and `site.db-wal` are read at different moments while checkpoints move pages
between them. Reproduced on real containers with Node 24's `node:sqlite` in WAL mode committing continuously, a
150 MB installer on the same volume, and Deploy's restic image (`restic/restic:0.18.1`):

| Backup taken | Restored copies | Result |
| --- | --- | --- |
| While the writer runs (Deploy's scheduled backup today) | 8 | 7 consistent, **1 corrupt** (`integrity_check` failed: out-of-order rowids, pages referenced twice; counter 53,120 vs 53,178 rows) |
| After stopping the writer (Archive) | 3 | 3 consistent, each identical to the live data at the moment it stopped (`integrity_check` ok, counter = rows) |

### Procedure (verified; uses only existing Deploy actions)

**Back up** (the site is unavailable for the duration of the backup, usually seconds once the first backup exists):

1. Application page → **Archive**, type `ARCHIVE <project>`. Deploy stops the containers (`compose stop`, so the
   app closes SQLite cleanly) and serves the paused notice.
2. **Backups → Back up now** for the same instance. Wait for *succeeded* and note the recovery point.
3. Application page → **Unarchive**. Check `/healthz` and a signed-in page.

**Restore:** **Backups → Restore** from a recovery point taken this way. Deploy restores into new volumes beside the
live data, verifies them, swaps, and starts the site *staged*; go live after checking it (see
[recovery](../phase-5/recovery.md)). A point taken with the site stopped contains a closed database, so nothing
else is needed. Then check `/healthz`, sign in, and download a file before going live.

**Scheduled backups** of this site remain crash-unsafe until one of these lands, each in its own PR:
(a) VlyntroBot writes a consistent copy on a schedule (`VACUUM INTO` or `node:sqlite`'s `backup()`) into `/data`, and
restores from it; or (b) Deploy gains a per-package option to stop the services around a backup. Until then, keep
scheduled backups on for the installers, and treat only Archive-taken points as database recovery points.

## 2. Staging release uploads behind the access gate

### The problem

A staged site sits behind Deploy's access gate (Caddy `basic_auth`), which uses the `Authorization` header. The site's
release-upload API also authenticates with `Authorization: Bearer <upload token>`, so one request could not carry
both. Before this change the gate's credentials were stripped (repository staging) or forwarded (other gated
sites), and the upload token never reached the app.

### The mechanism (Deploy change in this PR)

For every gated site, Deploy now renders:

```caddyfile
basic_auth { <gate user> <bcrypt hash> }
@upstream_credential header X-Vlyntro-Upstream-Authorization *
reverse_proxy @upstream_credential <app> {
	header_up Authorization {http.request.header.X-Vlyntro-Upstream-Authorization}
	header_up -X-Vlyntro-Upstream-Authorization
}
reverse_proxy <app> {
	header_up -Authorization
}
```

- `basic_auth` runs before `reverse_proxy` in Caddy's directive order, so the mapping applies only to a request that
  already passed the gate. The gate's own credentials never reach the app.
- A client that passed the gate sends the app's credential in `X-Vlyntro-Upstream-Authorization`; the app receives
  it as `Authorization`, exactly as in production, so the same app code path is tested.
- Without that header, no `Authorization` header reaches the app at all (not even an empty one). Caddy orders the
  `reverse_proxy` with a matcher before the one without.
- Production (no gate) is unchanged: `Authorization` reaches the app untouched. Cloudflare Access on
  `deploy.vlyntro.com` is not involved.

Verified with the pinned Caddy image (`caddy:2.10-alpine@sha256:4c6e91c6…530d`): no credentials 401; a bearer
token without the gate 401; the upstream header without the gate 401; gate only → app receives no
`Authorization` header; gate plus upstream header → app sees `Bearer <token>` and never the extra header. Unit test:
`ProxyGateTests.test_gate_credentials_stop_at_the_proxy_and_only_a_gated_request_carries_the_app_credential`.

### Staging procedure for the first signed release

1. **One VlyntroBot change first (its own PR):** set `RELEASE_PUBLIC_KEY` in `vlyntro-package.json` as a literal
   `"value"` instead of `"supply"`. It is a public key, so pinning it in the reviewed manifest is safe, and it is
   then present in the demo profile too. Deploy withholds operator-supplied values from demo-profile instances by
   design, so with `"supply"` a staged copy cannot verify any release.
2. Register the template with the image digest CI published, then create a **demo** for an internal customer (demo
   profile: access gate on, no internet egress, expiry). It runs as `demo-<slug>` at `<slug>.demo.vlyntro.com`.
3. Create the admin with **Reveal login**, sign in through the gate, and create a staging upload token in the site.
4. Upload the **signed** release batch from the Mac Studio through the gate. `upload-release.ts` accepts a `fetch`
   option, so wrap it to add both headers:

   ```ts
   const gate = "Basic " + Buffer.from(`${process.env.GATE_USER}:${process.env.GATE_PASSWORD}`).toString("base64");
   const fetchThroughGate: typeof fetch = (url, init = {}) => {
     const headers = new Headers(init.headers);
     headers.set("x-vlyntro-upstream-authorization", headers.get("authorization") ?? "");
     headers.set("authorization", gate);
     return fetch(url, { ...init, headers });
   };
   ```

5. Approve and publish in the staging site's Admin page, then check through the gate: the feed, a full installer
   download (size and SHA-512 match the feed), a `Range` request, and that an unsigned or altered file is refused.
6. Only then deploy the **same image digest** to production at `bot.vlyntro.com`, and repeat the upload with a
   production upload token. No unsigned or unapproved release is uploaded to either site.

## 3. Image allowlist and read-only registry login

Deploy pulls only images by digest and only from registries the server's root-owned policy allows.

**Allowlist on vlyntro-core-01** (as root; the agent re-reads its policy for every command, so no restart):

```bash
install -m 0644 /etc/vlyntro/agent-policy.json /etc/vlyntro/agent-policy.json.bak-$(date -u +%Y%m%dT%H%M%SZ)
jq '.packages.registries |= ((. + ["ghcr.io/vlyntro/"]) | unique)' /etc/vlyntro/agent-policy.json > /etc/vlyntro/agent-policy.json.new
chown root:root /etc/vlyntro/agent-policy.json.new && chmod 0644 /etc/vlyntro/agent-policy.json.new
mv /etc/vlyntro/agent-policy.json.new /etc/vlyntro/agent-policy.json
jq '.packages.registries' /etc/vlyntro/agent-policy.json
```

Also add `ghcr.io/vlyntro/` under **Settings → Server onboarding → Registries** so servers onboarded later get it.

**Read-only registry login** (only if the image is private): create a token that can only read packages (a classic
token with just `read:packages`, from a dedicated machine account if possible; no `repo`, no `write:packages`). The
agent runs as `vlyntro-agent` with home `/var/lib/vlyntro-agent`, and Deploy's Docker calls pass that `HOME`:

```bash
install -d -o vlyntro-agent -g vlyntro-agent -m 0700 /var/lib/vlyntro-agent/.docker
sudo -u vlyntro-agent -H docker login ghcr.io -u <machine account> --password-stdin < /root/ghcr-read-token
shred -u /root/ghcr-read-token
stat -c '%a %U' /var/lib/vlyntro-agent/.docker/config.json   # expect 600 vlyntro-agent
sudo -u vlyntro-agent -H docker pull ghcr.io/vlyntro/vlyntrobot-site@sha256:<digest from CI>
```

The token never goes into a package, a Compose file or Deploy's database. Rotate it by repeating the login.

## Tests behind this page

- Consistency: `docker` + `restic/restic:0.18.1` + `node:24-bookworm-slim`, writer committing in WAL mode with a 150
  MB file on the same volume; 8 live and 3 stopped backups restored and checked (`integrity_check`, counter = rows).
- Large files and ranges: the reference downloads service behind Caddy configured by `instances.site(...)` for a
  production site; 300 MiB upload and download, `Range: bytes=104857600-104857699`, `Range: bytes=0-9, 200-209`.
- Gate mapping: the pinned Caddy image with the rendered gate block and an upstream that echoes `Authorization`.
