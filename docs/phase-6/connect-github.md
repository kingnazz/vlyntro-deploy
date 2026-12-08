# Connect GitHub

Status: built, December 7, 2026. The owner chose All repositories, a 10-minute refresh plus **Refresh now**, operator
approval from administrator lists, and a key pasted in Settings. Not deployed.

## What changes for you

Today a repository appears in Deploy only after someone with root on `vlyntro-core-01` adds it to
`VLYNTRO_REPOSITORY_POLICY` in `/etc/vlyntro-deploy/phase5/fleet.env` and restarts the controller.

With this change:

1. You connect your GitHub account once, in **Settings → GitHub**.
2. Every repository you own, including ones you create later, appears in **Applications → GitHub repositories**.
3. A listed repository is **not** deployable yet. An operator opens it, reviews its release workflow, and approves it.
   The approval pins the same things the environment JSON pins today.
4. After approval, **Deploy from GitHub** works for that repository exactly as it does now.

## 1. The GitHub App

You create a private GitHub App on your account. Deploy never creates it for you.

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
3. **Builder.** Choose the framework (Next.js or static Vite), the job name, the runner and the image:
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

1. **A release workflow.** Copy `.github/workflows/reference-nextjs.yml` (or `reference-static.yml`), then change the
   repository and actor guard, the `IMAGE`, the `paths` filter and the build directory. It must publish exactly one
   `vlyntro-nextjs-release` (or `vlyntro-static-release`) artifact holding `release.json`. Its manifest is named
   `repo-` plus the first 24 hex characters of SHA-256 of the lowercased `owner/repository`, as the reference does.
2. **A Mac Studio runner.** Personal-account repositories cannot share runners, so each repository gets its own
   runner, following the per-repository Multipass VM pattern (`<repo>-ci-arm64`), with a unique label. Add that
   runner's name and label to `VLYNTRO_GITHUB_RUNNERS` (an administrator change in `fleet.env`). In an organization
   such as `Vlyntro`, a runner group limited to selected repositories and workflows can replace per-repository
   runners, but Deploy still pins one runner name per repository.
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

## Screenshots

Synthetic preview data (`ops/preview.py`), in [`docs/screenshots/connect-github`](../screenshots/connect-github):
the repository list, an approved repository, a changed workflow, a new repository, the approval page, the Settings
connect form and the not-connected state, plus iPhone views.
