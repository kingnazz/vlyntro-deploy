# Connect GitHub

Status: built, December 7, 2026. The owner chose:
- **All repositories**, refreshed every 10 minutes plus **Refresh now**.
- Operator approval from administrator lists. The App is created with one click (GitHub's App manifest flow); pasting
  the key of an App made by hand also works.
- For the easy path (sections 6 and 7): the Mac Studio's one-command provisioner, one-click approval of an unchanged
  template, production as a separate phase, and detection plus an AI suggestion that runs only when an operator asks.

In production since `phase-5.17`; the administrator lists were set on December 10, 2026. The one-click setup is new
in the next release.

## What changes for you

Today a repository appears in Deploy only after someone with root on `vlyntro-core-01` adds it to
`VLYNTRO_REPOSITORY_POLICY` in `/etc/vlyntro-deploy/phase5/fleet.env` and restarts the controller.

With this change:

1. You connect your GitHub account once, in **Settings → GitHub → Connect GitHub**: GitHub opens, you select
   **Create GitHub App** and then **Install**.
2. Every repository you own, including ones you create later, appears in **Applications → GitHub repositories**.
3. A listed repository is **not** deployable yet. An operator opens it, reviews its release workflow, and approves it.
   The approval pins the same things the environment JSON pins today.
4. After approval, **Deploy from GitHub** works for that repository exactly as it does now.

### Deploying a repository, step by step

1. **Applications → Deploy an application → Deploy from GitHub** lists your repositories in a dropdown: approved ones
   first, then the ones to set up. Choose one and select **Continue**. A repository the App does not list can still be
   typed in, under **A repository the GitHub App does not list**.
2. A repository that is not set up shows **Add the files on GitHub**. Each link opens GitHub's new-file page with the
   file already filled in (the release workflow, then the Dockerfile and other files the app needs if it lacks them).
   Select **Commit changes** on GitHub. Deploy never writes to GitHub: the App stays read-only and you commit under your
   own account. A file too long for a GitHub link (about 6 KB) is shown on **Release workflow** to copy instead.
3. The first time, the repository also needs its own Mac Studio builder (see section 3). The page says so until an
   administrator lists a runner for that repository.
4. **Read the workflow**, then **Approve**. An unchanged generated workflow needs no typed confirmation.
5. **Deploy** on the repository's page goes straight to the review. The application name is suggested from the
   repository and the only staging server is preselected, so **Deploy to staging** is the last click.

## 1. The GitHub App

### One click (recommended)

1. In Deploy, **Settings → GitHub → Connect GitHub**. Deploy explains what it will ask for; select **Continue to GitHub**.
2. GitHub opens with a private App already filled in: read-only Metadata, Contents and Actions, no webhook, installable
   only on your account. Select **Create GitHub App**. If GitHub says the name is taken, go back and add your account
   name to the App name.
3. GitHub sends you back to Deploy with a one-time code. Deploy exchanges it with GitHub for the App's ID and private
   key, checks the permissions are exactly read-only, and seals the key with the controller's vault. Nobody downloads
   or copies a key file. GitHub also returns a client secret and a webhook secret; Deploy discards both.
4. GitHub's **Install** page opens. Choose **All repositories** (or select some) and select **Install**.
5. GitHub sends you back again, and Deploy lists your repositories.

How it stays safe without JavaScript and without a public path:

- The App manifest is a plain HTML form that your browser posts to `github.com`. Only that one hand-off page allows a
  form to leave Deploy (`form-action 'self' https://github.com`); every other page keeps `form-action 'self'`.
- GitHub's two returns (`/github/created` and `/github/installed`) reach Deploy through your own browser, behind
  Cloudflare Access like every page. They are GET requests by GitHub's design, so instead of the form token each one
  carries a one-time `state` that Deploy issued to you. The first works only for the operator who started and only once;
  both expire after an hour, like GitHub's code.
- Between creating and installing, the sealed key waits as a pending App. If GitHub does not bring you back after the
  installation, **Finish connecting** in Settings completes it; **Start over** deletes the pending key (then also
  delete the App on GitHub).

### By hand

You can still create the App yourself and paste its ID and key, under **Use an App you created yourself**:

1. GitHub → **Settings → Developer settings → GitHub Apps → New GitHub App**.
2. Name: `Vlyntro Deploy (kingnazz)`. Homepage URL: `https://deploy.vlyntro.com`.
3. **Webhook:** untick **Active** (see "Refresh" below).
4. **Repository permissions:** Metadata *Read-only*, Contents *Read-only*, Actions *Read-only*. Nothing else.
   No account or organization permissions.
5. **Where can this GitHub App be installed:** *Only on this account*.
6. Create it, note the **App ID**, and **Generate a private key** (a `.pem` file downloads).
7. **Install App** on your account and choose one of:
   - **All repositories**: new repositories appear in Deploy on their own.
   - **Only select repositories**: you add each repository on GitHub first. Narrower, but new ones do not appear
     until you add them.
8. In Deploy, **Settings → GitHub**: paste the App ID and the private key. Deploy finds the installation, seals the key
   with the controller's vault (as it does the Cloudflare token), and lists the repositories.

Deploy signs a short JWT with the key, exchanges it for a one-hour installation token, and uses that token for
everything: listing repositories, reading the workflow, and reviewing releases. The "GitHub read token" field on the
review form stays for repositories outside the installation.

**Refresh.** The controller re-lists repositories every 10 minutes from its existing tick, and **Refresh now** does it
at once. A webhook would be faster, but GitHub would have to reach Deploy, which sits behind Cloudflare Access. That
means a public path that skips Access. This design does not add one.

## 2. Approve this repository (operators only)

**Applications → GitHub repositories → *repository* → Approve for deployment.**

1. **Branch and workflow.** Pick the release branch (the default branch is preselected) and a workflow file from
   `.github/workflows/` at that branch's current commit.
2. **Read the workflow.** Deploy shows the file's full text, its commit and its Git blob hash. This is the
   review the environment JSON relied on happening elsewhere.
3. **Builder.** Choose the framework (Next.js, Node.js server or static Vite), the job name, the runner and the image:
   - **Runner**: picked from an administrator list in `fleet.env` (`VLYNTRO_GITHUB_RUNNERS`, each a runner name and
     label). An operator cannot type a new one.
   - **Image**: prefilled as `ghcr.io/<owner>/<repository>`; it must start with a prefix in `VLYNTRO_GITHUB_IMAGE_PREFIXES`.
4. **Confirm.** Type `APPROVE owner/repository`. Deploy stores the approval with GitHub's numeric repository ID (from
   the API, never typed), the exact blob hash, branch, job, runner, label, image and framework, who approved it and
   when. The approval is written to the audit log and to the repository's activity.

Afterwards:

- **Workflow changed.** Any edit to the approved workflow changes its blob hash. Reviews then fail, as they do
  today, and the list shows *Workflow changed* with a **Review the new version** button that runs the same steps.
- **Revoke.** Typing `REVOKE owner/repository` removes the approval. Running applications keep running.
  New reviews and pending updates are refused because the policy digest no longer matches.
- **Existing environment entries** keep working. They show as *Set by administrator* and cannot be changed or
  revoked from the dashboard. An empty `VLYNTRO_REPOSITORY_POLICY` is fine once everything is approved here.
- **Disconnect** in Settings deletes the sealed key. Approvals stay, but reviews then need a pasted read token.
- Deployment stays **staging only** (non-production servers with repository staging enabled), as in Phase 6.1.

## 3. What a new repository still needs before it can deploy

Approval only pins what already exists. Each repository also needs:

1. **A release workflow.** Copy `.github/workflows/reference-nextjs.yml` (or `reference-node.yml` or `reference-static.yml`), then change the
   repository and actor guard, the `IMAGE`, the `paths` filter and the build directory. It must publish exactly one
   `vlyntro-nextjs-release` (or `vlyntro-node-release` or `vlyntro-static-release`) artifact holding `release.json`. Its manifest is named
   `repo-` plus the first 24 hex characters of SHA-256 of the lowercased `owner/repository`, as the reference does.
2. **A Mac Studio runner.** Personal-account repositories cannot share runners, so each repository gets its own
   runner, following the per-repository Multipass VM pattern (`<repo>-ci-arm64`), with a unique label. Add that
   runner's name and label to `VLYNTRO_GITHUB_RUNNERS` (an administrator change in `fleet.env`). In an organization
   such as `Vlyntro`, a runner group limited to selected repositories and workflows can replace per-repository
   runners, but Deploy still pins one runner name per repository.
   A runner in `VLYNTRO_GITHUB_RUNNERS` without `repositories` does not count as any repository's builder on its
   page: list the repository in the runner's `repositories`.
3. **Image access.** The workflow pushes to GHCR with its own `GITHUB_TOKEN`. If the package is private, the staging
   agent needs pull-only access, and its registry prefix must be allowed in the agent policy.
4. **Branch protection** on the release branch, so only you can push the commits the trusted workflow builds.

An unapproved repository's page lists these needs. An approved one shows a **Ready to deploy** checklist: App
connected, workflow unchanged since approval, runner still listed, image prefix still allowed, and a staging server
with repository staging enabled. The successful run and its release artifact are checked by the review itself, as before.

## 4. What changes in the threat model

| | Today | With Connect GitHub |
| --- | --- | --- |
| Who decides a repository is trusted | Root on `vlyntro-core-01`, editing `fleet.env` | An Access operator, in the dashboard, with a typed confirmation |
| Which runners and images can be trusted | Anything root writes | Only those in the administrator lists in `fleet.env` |
| GitHub credential Deploy holds | Optional pasted per-repository read token, used once | An App private key, sealed in the vault, that can mint read tokens for every installed repository |
| New repositories | Invisible | Listed, but not deployable until approved |
| Inbound internet paths | None besides Access | None (no webhook) |

What this means in practice:

- **Broader read access.** With *All repositories*, a stolen App key can read the source code and Actions artifacts of
  every repository you own, including private ones and ones created later. It cannot push, change workflows, start
  builds or change settings: the App has no write permission. The key is sealed like the Cloudflare token and is
  included, sealed, in controller backups. To rotate it, generate a new key on GitHub, paste it, and delete the old
  one. *Only select repositories* limits this to the repositories you pick.
- **The trust decision moves into the dashboard.** A stolen operator session (Cloudflare Access plus the dashboard's
  CSRF check) could approve a repository. To get a malicious build deployed, an attacker would also need a build on
  an allowlisted Mac Studio runner and an image under an allowed prefix. Both stay administrator-owned. Deployment
  stays staging-only. Every approval is audited with its author.
- **Listing never means trust.** Repository names and metadata from GitHub are bounded, escaped and only displayed.
  Reviews still check the exact workflow blob, the first-attempt successful run, the runner, the artifact hash, the
  image digest and the manifest, as before.
- **Forks and archived repositories** are listed but marked, and cannot be approved.

## 5. Turning it on (administrator)

Nothing changes until all three are set. Production moves only through `ops/rollout` and `HANDOFF.md`, with the
owner's approval.

1. In `/etc/vlyntro-deploy/phase5/fleet.env`, list the trusted builders:

   ```bash
   VLYNTRO_GITHUB_RUNNERS='[{"runner":"vlyntro-deploy-mac-studio","label":"vlyntro-deploy-mac-studio-linux-arm64"}]'
   VLYNTRO_GITHUB_IMAGE_PREFIXES=ghcr.io/kingnazz/
   ```

   A runner entry may add `"repositories": ["owner/name"]` to limit it to those repositories. Malformed JSON means
   no runners, so approvals stay off.
2. The controller needs outbound HTTPS to `api.github.com`, which it already uses for reviews.
3. The owner connects the App in **Settings → GitHub** (section 1).

Existing `VLYNTRO_REPOSITORY_POLICY` entries keep working unchanged. The new tables are additive, so the previous
image still opens the database for a rollback.

## 6. The easy path: a coding agent builds, Deploy ships

Built after the first version, for the owner's way of working: Claude, Codex or Antigravity builds an app and
pushes it to GitHub, and Deploy takes it from there. Two rules stay the same: the build is pinned and reviewed, and
deploying is an operator action.

What a new repository needs today, and how each step gets shorter:

| Step | Today | Proposed |
| --- | --- | --- |
| Release workflow | Copy a reference workflow and edit five places by hand | Deploy shows a ready-to-commit workflow filled in for that repository. You paste it, or tell your agent to commit it. A **Deploy kit** page gives the agent its instructions (Dockerfile, port, `/health`) |
| Review the workflow | Read the full file, then type `APPROVE owner/repo` | If the file matches the Vlyntro template exactly, the page says **Matches the Vlyntro template** and Approve is one click. A custom workflow still needs the full read and the typed confirmation |
| Builder | An administrator creates a runner VM and edits `fleet.env` | The **Release workflow** page shows the Mac Studio command (`provision-repository.py apply owner/repo`, which already exists in `~/Infrastructure/github-actions`) and the exact `VLYNTRO_GITHUB_RUNNERS` entry for the runner it creates |
| What is missing | A list of needs | A live checklist on the repository page: workflow found, runner listed, approved, last release run succeeded, staging server ready. Each step says what to do next |

Trade-offs:

- **The template.** Deploy cannot commit the workflow itself: the App is read-only. Giving it *Contents: write* and
  *Pull requests: write* would let Deploy open the pull request for you. It would also let a stolen key change code in
  every repository, so this design keeps the App read-only.
- **One-click Approve.** This applies only to a byte-for-byte template match, where nothing is left to review. The
  typed confirmation is there to catch a misclick on an unreviewed file, so custom workflows keep it.
- **Runners.** GitHub does not let repositories on a personal account share a runner, so each repository still gets
  its own runner. The provisioner makes that one command; each VM uses Mac Studio memory and disk.
  **Gap:** the provisioner's generic guest has no Docker today. The release job needs rootless Docker with Buildx and
  AMD64 emulation, as on Vlyntro Deploy's own runner. Adding that profile to the provisioner is a separate change in
  `~/Infrastructure/github-actions`.

  The alternative is to move the repositories to the `Vlyntro` organization and use one runner group limited to
  selected workflows. That gives one shared pool, but:
  - GitHub documents that restriction for paid plans, so it would likely need the Team plan. That is a purchase, and
    the owner decides it.
  - Every repository has to be transferred.
  - The runners must be ephemeral, so one repository's build cannot leave anything behind for the next.
  - Deploy would pin the runner group instead of a runner name.
- **Production.** Repository apps deploy to staging only, as in Phase 6.1. Taking them to production needs runtime
  secrets, a production profile, backups and domains (Phase 6.2). This proposal does not include it; production stays
  a separate step that the owner approves.

### How it works

- The template is `.github/workflows/vlyntro-release.yml`, generated by `release_kit.workflow()` from fixed values.
  These are the repository, its owner as the only allowed actor, the release branch, the runner label (the
  administrator's runner for that repository, or the provisioner's name for it) and the default image. Its job is
  `Build and publish release` and it builds from the repository root. A test runs its release script and passes the
  output through the same manifest checks a review uses.
- **One-click Approve** is offered only when the file at the branch head is byte-for-byte the template for a runner
  that is already on the administrator's list and for an allowed image. The server checks the match again when
  Approve is posted. The approval pins exactly what a typed approval pins, and the audit entry says
  "unchanged Vlyntro template". Any other file needs the typed confirmation.
- The **Release workflow** page (`/applications/github/<id>/workflow`) shows the workflow plus `Dockerfile`,
  `.dockerignore`, and `app/health/route.js` (Next.js) or `serve.mjs` (static). It also shows a block of instructions
  to paste into Claude, Codex or Antigravity, the Mac Studio command, and the runner entry.
- The repository page has a **Steps to deploy** checklist, with what to do next for each step that is not done yet:
  - App connected
  - a supported app
  - the workflow committed
  - a runner listed
  - approved
  - the last release run succeeded
  - a staging server ready

  **Deploy from GitHub** appears once the steps a deployment needs are done.

## 7. Optional: work out how to deploy a repository

When a repository is listed, Deploy works out how it builds. The controller checks up to five new or pushed
repositories after each listing, and **Check again** checks one at once. This happens in two layers, and neither one
deploys.

1. **Detection, with no AI.** Deploy uses the installation token to read a short, fixed list of files at the default
   branch: `package.json`, lockfiles, `Dockerfile`, `next.config.*`, `vite.config.*`, `requirements.txt`,
   `pyproject.toml`, `.nvmrc`, `.node-version` and `.env.example`. It reports the framework, package manager, build
   and start commands, port, runtime version, and the *names* of the environment variables from `.env.example`.
   - Each file is capped in size, and the total is bounded.
   - Nothing leaves the controller.
   - The result says whether Deploy supports the repository today (Next.js or static Vite) and what is missing.
2. **A small AI model, only when detection is unsure.** Claude Haiku 5.5 reads the same bounded files plus the
   top-level file list, and returns a proposed plan in a fixed format. The operator sees the plan and the workflow it
   would produce, and decides.
   - **Cost.** About $0.002 per scan: roughly 8,000 tokens in and up to 3,000 out, at $0.10 / $0.50 per million
     tokens.
   - **What it can do.** It only proposes. It never sees `.env` files or secrets: names matching
     `.env`, `*.pem`, `*key*` or `*secret*` are never read. It never picks the runner or the image, which still come
     from the administrator lists, and it never deploys.
   - **Repository content.** Repository files are untrusted input, so a repository could try to steer the model. Its
     answer is only displayed, escaped, and checked against the fixed format before anything is shown.

Decisions for the owner:

- **Sending code to Anthropic.** The scan sends the content of the selected files to Anthropic. That needs your
  Anthropic API key and your OK. It runs only when an operator clicks **Suggest with AI**, never automatically.
- **Where the key lives.** On the controller it is pasted in Settings and sealed in the vault, like the GitHub key.
  On the Mac Studio, the scan runs on the build side instead, and the controller never holds the key.
- **The controller image.** Calling Claude from the controller adds the official `anthropic` Python package to the
  image, plus outbound HTTPS to `api.anthropic.com`.

The owner chose the controller. The key is pasted in **Settings → GitHub → AI suggestions** and sealed (`github_ai`
table), and it can be removed by typing `REMOVE AI key`. **Suggest with AI** appears to operators only when detection
is unsure, and the server refuses it otherwise.

The request uses `anthropic==2.18.0` with model `claude-haiku-5-5`, low effort, and structured output in a fixed JSON
schema. It sends only:
- the top-level names;
- the fixed files;
- the variable names from `.env.example`.

The answer is checked and bounded, stored with the token counts and cost, written to the audit log, and only displayed.

## Screenshots

Synthetic preview data (`ops/preview.py`), in [`docs/screenshots/connect-github`](../screenshots/connect-github):

- the repository list, with what was detected for each repository;
- an approved repository and a changed workflow;
- a repository whose template is committed (`github-new`);
- one-click approval (`github-approve`);
- a repository an agent just pushed (`github-new-agent`);
- an AI suggestion (`github-ai`);
- the Release workflow page;
- the Settings connect form and the not-connected state;
- iPhone views.
