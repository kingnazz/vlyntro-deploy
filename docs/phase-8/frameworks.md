# Framework profiles

Status on **December 8, 2026**: the `node` profile is implemented and tested on a branch stacked on Phase 8. It is
**not merged, not released and not deployed**. Its reference workflow has **not yet run** on the Mac Studio runner.

A framework profile is everything Deploy fixes in advance for one kind of repository application:

- how it is recognised from `package.json`;
- the release artifact name its workflow uploads;
- the Dockerfile, extra files and release workflow the release kit generates;
- the port, health check, limits and whether it may have runtime settings and data.

The approved workflow names one profile. A review refuses a commit whose `package.json` belongs to another profile, and
evidence uploaded under another profile's artifact name, even from the same run.

## Support matrix

| | Next.js (`nextjs`) | Node.js server (`node`) | Static site (`static`) |
|---|---|---|---|
| Recognised by | `next` | `express`, `fastify`, `hono` or `koa`, **and** a `start` script | `vite` |
| Release artifact | `vlyntro-nextjs-release` | `vlyntro-node-release` | `vlyntro-static-release` |
| What runs | `node server.js` (standalone output) | the `start` script, through `vlyntro-start.mjs` | `serve.mjs` serving `dist/` |
| Port | 3000 | 3000 | 8080 |
| Health | `GET /health` → 200 (`app/health/route.js`) | `GET /health` → 200, written by the app | `GET /health` → 200 (`serve.mjs`) |
| Runtime settings | Yes, operator-supplied | Yes, operator-supplied | No (configuration is built in) |
| Database, migrate, worker, volumes (`vlyntro.json`) | Yes | Yes | No |
| Limits checked in the generated workflow | 256 MB, 0.5 CPU, 64 processes, no network | the same | the same |
| Reference app | `ops/reference-nextjs` | `ops/reference-node` (Hono) | `ops/reference-static` |
| Reference workflow | `reference-nextjs.yml` | `reference-node.yml` | `reference-static.yml` |

Every profile runs as one container as the `node` user, on a read-only root, from
`node:24-bookworm-slim` pinned by digest, built for `linux/amd64` on the approved Mac Studio runner.

### Not supported

| Recognised | Why not, today |
|---|---|
| NestJS (`@nestjs/core`) | Its build and start conventions differ; it is detected and reported, never built. |
| A supported server **without** a `start` script | Deploy has no command to run. Detection says to add one. |
| Remix, React Router (server), Astro, SvelteKit, Nuxt, TanStack Start | Each needs its own profile. |
| Django, FastAPI, Flask, other Python | No Python profile. |
| A Dockerfile alone | Deploy builds only from a profile's fixed Dockerfile shape. |

## Which profile wins

Detection is the same in the release kit (`release_kit.detect`) and in the review (`repositories.framework_of`):

1. `next` in dependencies → **Next.js**, even if Express or Vite is also present.
2. Remix, Astro, SvelteKit and the other recognised frameworks → **not supported**. Only the release kit looks for
   these; the review relies on the operator having approved the right profile.
3. Express, Fastify, Hono or Koa, a non-empty `start` script and no `@nestjs/core` → **Node.js server**. If `vite` is
   also present the release kit marks it *not sure*: the start script must serve the built pages.
4. `vite` → **static site**. A static site that also depends on a server is marked *not sure*.
5. A server without a `start` script, or NestJS → **not supported**, with a note.

## The Node.js server profile

What the release kit gives a repository:

- **Dockerfile.** `npm ci`, then `npm run build --if-present`, then `npm prune --omit=dev`, in a build stage. The
  runtime stage copies `/app` owned by root and readable by everyone (the Mac worker's umask is 0077), sets
  `NODE_ENV=production HOST=0.0.0.0 PORT=3000`, switches to `USER node` and runs `node vlyntro-start.mjs`.
- **`vlyntro-start.mjs`.** A dependency-free launcher that runs the `start` script with `node_modules/.bin` on the path
  and forwards `SIGTERM`, `SIGINT` and `SIGHUP` to it, so the server can close its connections when Deploy stops it.
  - `npm start` is not used because npm writes logs under the home directory, which is read-only.
  - `node --run start` is not used because it does not forward `SIGTERM`: as PID 1 the stop would wait for the kill
    timeout, and outside PID 1 the server is left running.
- **`.dockerignore`** and the **release workflow**, from the same fixed template as Next.js. The workflow differs from the
  Next.js one only in the artifact name and the `framework` value, so `release_kit.match` still tells them apart.

What the repository must do:

1. Add a `start` script, for example `node server.js`. A TypeScript server adds a `build` script.
2. Listen on `PORT` (3000) on all interfaces. Fastify needs `host: '0.0.0.0'`.
3. Answer `GET /health` with 200 without contacting a database.
4. Write nothing to its own files. Data goes to a `vlyntro.json` volume under `/data`.

A server that uses PostgreSQL declares it in `vlyntro.json` exactly as a Next.js app does. The release kit reports a
missing declaration when it sees a PostgreSQL client or `DATABASE_URL`.

## Checked here, and not yet

Checked by the test suite:

- the template workflow writes release evidence that the review accepts for each profile;
- `match` recognises each unchanged template and nothing else;
- the reference Dockerfile's runtime stage is byte-for-byte the template's, and `vlyntro-start.mjs` matches the kit copy;
- the launcher runs the start script and a `SIGTERM` stops it cleanly (when Node.js is installed);
- a `node` release is reviewed against its own workflow, job and artifact, staged, and shows "Node.js server";
- Next.js evidence is refused under a `node` policy and the reverse;
- a `node` release keeps a database, migration, worker and volumes; a static site still cannot.

Checked by hand on a Mac with Node.js 24: the reference server answers `/health` from a read-only directory, refuses a
forwarded `Authorization` header, and stops on `SIGTERM` through the launcher.

**Not yet verified:**

- `reference-node.yml` has not run on the Mac Studio runner, so the `linux/amd64` image, its size and its memory use
  under emulation are unmeasured.
- No Node.js server release has been staged or promoted on a real server.
- After merge, an administrator approves `reference-node.yml` (blob pin) and adds the image prefix
  `ghcr.io/kingnazz/vlyntro-deploy-node-reference` before the reference can be reviewed.
