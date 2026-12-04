# Preparing bot.vlyntro.com (website, downloads and update feed)

Status on December 3, 2026: a reference service and package are in the repository and pass their tests. Nothing is
deployed, no DNS or Cloudflare record exists for `bot.vlyntro.com`, and the VlyntroBot repository is untouched.

## What the reference provides

`ops/reference-downloads/` is a standard-library Python service, packaged as a `website` with one persistent
`releases` volume (class `customer`, so it is in the server's recovery points):

| Path | Who | What |
| --- | --- | --- |
| `GET /`, `/assets/...` | Anyone | The product website from `www/`. |
| `GET /updates/<channel>/<file>` | Download token | The electron-updater **generic** feed (`latest.yml`, `latest-mac.yml`, `latest-linux.yml`, installers, `.blockmap`). Single and multiple byte ranges, so differential updates work. Feeds are `no-store`; installers are `immutable`. |
| `POST /api/link` | Download token | A signed link to one installer, valid for five minutes, for a browser download button. |
| `GET /d/<version>/<file>?expires=&signature=` | Signed link | The installer, as an attachment. |
| `PUT /publish/<version>/<file>` | Publish token | Upload from the Mac Studio release job. A file cannot be replaced once written. |
| `POST /publish/<version>/promote` | Publish token | Checks every file each feed names against its `sha512` and `size`, then switches the channel atomically. |
| `POST /publish/rollback` | Publish token | Switches a channel back to a release it served before. |

The service never alters a file, so Authenticode and Apple notarization signatures and the feed's `sha512` stay
valid end to end. Tokens are configured as SHA-256 hashes; the download and publish tokens must differ.

Evidence: `test_downloads.py` (8 tests), and a read-only container smoke test (user 10001, read-only root, all
capabilities dropped): upload 201, verified promotion 200, the downloaded installer byte-identical, no token 401,
and the channel still served after a restart.

## How VlyntroBot would use it (no change made to its repository)

```yaml
# electron-builder
publish:
  provider: generic
  url: https://bot.vlyntro.com/updates/stable
```

```js
// main process, before checkForUpdates()
autoUpdater.requestHeaders = { Authorization: `Bearer ${downloadToken}` }
```

A token shipped inside the app gates casual access; it is not a per-user secret. For per-customer access, issue each
customer a token and list every hash in `DOWNLOAD_TOKEN_SHA256` (comma-separated); revoking one is a variable change.

## Release flow (Mac Studio)

1. Build and sign on the Mac Studio (signing keys never leave it).
2. `PUT` each installer and `.blockmap`, then each `latest*.yml`, to `/publish/<version>/`.
3. `POST /publish/<version>/promote` with `{"channel": "beta"}`, test, then `{"channel": "stable"}`.
4. If a release misbehaves, `POST /publish/rollback` with the previous version.

## Before a real deployment (owner decisions)

- Deploy it as a production application **without** the basic-auth access gate: Caddy's `basic_auth` would take the
  `Authorization` header the updater sends. The service's own tokens protect the feed.
- Create `bot.vlyntro.com` through Deploy's domain flow, and keep Cloudflare from caching `/updates/` and `/d/`
  (the service sends `no-store` on feeds; confirm no cache rule overrides it).
- Choose upload size (`MAX_UPLOAD_BYTES`, default 2 GiB) and how many old releases to keep on the volume.
- Generate the tokens on the Mac Studio, store the publish token only in its release job, and enter the hashes in
  Deploy.
