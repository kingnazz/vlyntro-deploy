# CRM package contract (`vlyntro.package/v1`)

A package describes how to run one CRM anywhere. It lives in the CRM's own
repository as `vlyntro-package.json`, next to the code, and CI publishes it
with the image digests it built. It never names a server, a provider, a
domain or a customer: those belong to the *instance* Deploy creates from it.
That keeps the application and its GitHub repository independent of where
it is hosted.

Deploy validates every manifest (`package.validate`) and the agent renders
Compose from it with fixed security defaults. A manifest cannot ask for
privileged containers, host networking, host paths, extra capabilities,
published ports or the Docker socket; unknown keys are refused.

Two working examples:

- [`docs/phase-3/packages/vlyntro-crm.json`](packages/vlyntro-crm.json): the
  real `kingnazz/vlyntro-crm` mapped to the contract.
- [`ops/reference-crm/vlyntro-package.template.json`](../../ops/reference-crm/vlyntro-package.template.json):
  a synthetic CRM that implements every hook; CI runs it end to end.

## Manifest reference

| Key | Required | Meaning |
| --- | --- | --- |
| `schema` | yes | `vlyntro.package/v1` |
| `name`, `version`, `title` | yes | Slug, version string, display name. A version is immutable once registered. |
| `source` | no | `repository` (`owner/name`) and full commit `revision`, for provenance. |
| `images` | yes | Named images, each pinned `registry/repo@sha256:…`. Built in CI, never on a server. |
| `database` | no | `engine: postgres`, digest-pinned `image`, `name`, `user`. Credentials are generated per instance on the server. |
| `public` | yes | `service` that serves HTTPS, hostname `roles` (for example `app`, `proposals`, `invoices`, `portal`) and the `primary` role. |
| `services` | yes | Per service: `image` key, `command` (argument list, no shell), `port` and `health` path for the public service, `volumes`, `tmpfs`, `read_only`, `healthcheck` (`["CMD", …]` or `["NONE"]`), `singleton`, `demo: running \| stopped`, and default `resources` per profile. |
| `volumes` | no | Named volumes with a data `class`: `customer`, `configuration` or `cache`. |
| `jobs` | migrate if database | One-off commands: `migrate`, `seed-demo`, `create-login`, `export`, `import`, `verify`. Each has an `image`, `command`, optional `env`, `timeout`. |
| `env` | no | Each variable has exactly one source: `value` (a template), `generate` (`hex32`, `hex16`, `base64-32`, `password`), or `supply: true` (production-only, entered at go-live). `profiles` limits it to `demo` or `production`; `demo` overrides the value in demos. |
| `branding` | no | Fields an operator fills per customer: `text`, `color`, `url`, `email`. |
| `modules` | no | Feature switches shown as checkboxes; exposed as `{module.<key>}` (`true`/`false`) and `{modules}` (comma list). |
| `login` | no | `password` (a job receives `{login.email}` and `{login.password}`) or `gate` (Deploy's access gate only). |
| `outbound` | no | `env`: the app's outbound kill switch; Deploy sets it to `disabled` in demos and until go-live. |
| `promotion` | no | `modes`: `clean` (always) and `selective` (needs `export` and `import`). |

Placeholders in `env` values: `{url}`, `{hostname}`, `{url.<role>}`,
`{hostname.<role>}`, `{profile}`, `{project}`, `{outbound}`, `{modules}`,
`{module.<key>}`, `{branding.<key>}`, `{db.url}`, `{db.host}`, `{db.name}`,
`{db.user}`, `{db.password}`. Login credentials may only reach jobs, through
their `env`, never a long-lived variable or a command argument.

## What Deploy guarantees in a demo

- The app runs on an internal Docker network with **no internet egress**. Email,
  webhooks and API calls cannot leave, whatever the app does.
- Variables marked `profiles: ["production"]` and every `supply` value are
  never present. Services with `demo: stopped` are scaled to zero.
- The outbound kill switch (`outbound.env`) is `disabled`.
- An access gate (generated bcrypt credentials at the proxy) sits in front of
  the app, and responses carry `X-Robots-Tag: noindex, nofollow`.

Production instances start the same way (`activation: staged`): singletons
stopped and outbound disabled until an operator approves go-live.

## Job contract

Jobs run as one-off containers with the app's environment, on the project's
private network, with the project's volumes and a scratch volume at
`/vlyntro/transfer`. They must be idempotent and print one JSON object as the
last line of standard output, including `"ok": true` on success.

| Job | Inputs | Output |
| --- | --- | --- |
| `migrate` | none | Apply schema migrations forward. |
| `seed-demo` | `{login.*}` if needed | Load synthetic data. **Tag every row it creates** (for example a `seed_batch` column) so it can never be exported. |
| `create-login` | `{login.email}`, `{login.password}` | Create or reset an owner account. Used for demo logins, rotation and the production owner. |
| `export` | `VLYNTRO_SCOPES` (`configuration`, `customer`), `VLYNTRO_EXCLUDE=synthetic`, `VLYNTRO_DRY_RUN` | Write the selection to `/vlyntro/transfer`; report `counts` (and `excluded_synthetic`). Dry run reports counts only. |
| `import` | the transfer volume | Load the selection; report the same `counts`. Deploy compares them with the export. |
| `verify` | `VLYNTRO_PROFILE` | Report `checks`; production must have zero synthetic rows. |

## Standard variables apps should read

`VLYNTRO_BRAND_NAME`, `VLYNTRO_BRAND_COLOR`, `VLYNTRO_BRAND_LOGO_URL`,
`VLYNTRO_MODULES` and `VLYNTRO_OUTBOUND` (`disabled` | `live`). Reading them at
runtime is what lets one image serve every customer's branded demo.

## Vlyntro CRM sales events

Deploy accepts signed events at `POST https://agents.vlyntro.com/v1/crm-events`
(service-token Access application). The body is JSON; the header is
`Vlyntro-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">`
with the shared secret from the controller's `crm-webhook-secret` file. Events
older than five minutes are rejected; repeated `id`s are ignored.

```json
{"id": "evt_8c1f…", "type": "invoice.paid", "customer": {"ref": "<Vlyntro CRM company id>", "email": "owner@example.com"}}
```

Types: `proposal.sent` → Proposal, `proposal.accepted` → Won,
`invoice.paid` → Paid, `customer.lost` → Lost, `subscription.cancelled` →
Churned. Customers never move backwards from an event.

## Adoption checklists

Findings from reading each repository (no changes were made to them).

**kingnazz/vlyntro-crm** (Next.js 16, Prisma, PostgreSQL 17, Better Auth)

- CI already pushes `vlyntro-crm` and `vlyntro-crm-migrator` images by SHA tag
  (`.github/workflows/ci.yml`). Also output the pushed **digests** and publish
  the manifest with them.
- `src/proxy.ts` hard-codes `proposals.vlyntro.com` and `invoice.vlyntro.com`;
  derive hosts from `PUBLIC_PROPOSAL_URL` / `PUBLIC_INVOICE_URL` / `PUBLIC_PORTAL_URL`.
- Branding is hard-coded (`src/app/globals.css`, `src/components/app/logo.tsx`,
  `src/app/layout.tsx`); read the standard branding variables.
- Seeded rows are only weakly marked (`Company.tags` contains `demo`). Add a
  seed-batch marker before enabling selective promotion; until then promotions
  use clean mode.
- Admin bootstrap exists (`scripts/create-user.ts` with `USER_PASSWORD`): mapped
  to `create-login`.
- Emit sales events from `recordClientDecision` (`src/server/services/proposal-decisions.ts`)
  and `syncInvoiceStatus` (`src/server/services/finance.ts`), the single point
  where an invoice becomes paid.

**Vlyntro/DavidsFlooring-CRM-VPS** (Next.js 16, Drizzle, PostgreSQL 16, Entra ID)

- `deploy/scripts/deploy.sh` builds images **on the VPS**. Move the build to CI
  and publish digests.
- "David's Flooring" is hard-coded in about 19 files; the demo login is a
  password-less picker (`src/app/auth/demo/route.ts`). Deploy's access gate
  protects demos; production uses Entra (`BOOTSTRAP_ADMIN_EMAIL`).
- Only `users.is_demo` marks seed data. Customers, leads, jobs and invoices
  need a seed marker before selective promotion.

**kingnazz/summitcrm-alpha** (Next.js 16, Drizzle, PostgreSQL 17)

- `scripts/seed.ts` already refuses without `ALLOW_DEMO_SEED=true` and reads
  `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD`: map them to `{login.*}` in `seed-demo`.
- Images are local tags (`summitcrm:local`); publish digests from CI.
- `docs/ARCHITECTURE.md` already calls for a clean production database or only
  expressly authorized records, which is what clean and selective modes provide.
