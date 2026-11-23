# GitHub App setup

Ephemeral talks to GitHub as a **GitHub App** that you create and own. The
App receives `pull_request` webhooks, clones PR code with short-lived
installation tokens, and reports back through a PR comment, commit statuses
and deployments.

Before you start, decide on your **webhook host**: the public hostname
GitHub will deliver to, for example `ephemeral.example.com`. How it reaches
your machine depends on the ingress mode (see [`INGRESS.md`](./INGRESS.md)).
It is stored in `.env` as `EPHEMERAL_TUNNEL_HOST`.

## 1. Create the App

Go to **Settings → Developer settings → GitHub Apps → New GitHub App**. For
an org, use **Org settings → Developer settings → GitHub Apps** instead.

| Field | Value |
|---|---|
| GitHub App name | anything unique, e.g. `ephemeral-previews-acme` |
| Homepage URL | your repo or org URL (GitHub only displays it) |
| Callback URL / Setup URL / Device flow | leave empty. Ephemeral does not use user OAuth. |
| Webhook → Active | ✔ |
| Webhook URL | `https://<webhook-host>/webhook` |
| Webhook secret | a long random string: `openssl rand -hex 32` |
| SSL verification | Enabled |

Keep the webhook secret, because the installer asks for it
(`GITHUB_WEBHOOK_SECRET`). Ephemeral refuses to start without one: an empty
secret would let anyone forge deliveries.

### Repository permissions

| Permission | Access | Used for |
|---|---|---|
| Metadata | Read-only (mandatory) | repo lookups and the collaborator-permission check behind the fork label |
| Contents | Read-only | cloning the PR head (`refs/pull/{n}/head`) |
| Pull requests | Read & write | reading PR state and the sticky preview comment |
| Commit statuses | Read & write | the `ephemeral/preview` status on the head commit |
| Deployments | Read & write | the preview environment link on the PR |

Leave everything else at **No access**. That includes organization
permissions such as Members, which Ephemeral never needs.

### Subscribe to events

Tick **Pull request** only. `installation` and `installation_repositories`
are always delivered to Apps, and Ephemeral uses them to tear down previews
when the App is uninstalled or a repo is removed.

### Where can this GitHub App be installed?

Choose **Only on this account**. A public App can be installed by anyone,
and every installation's PRs would build and run code on your host. The
trust policy below is a second line of defense, not a substitute.

Click **Create GitHub App**.

## 2. Collect the credentials

1. On the App's **General** page, note the **App ID** (`GITHUB_APP_ID`).
   The Client ID is optional (`GITHUB_APP_CLIENT_ID`).
2. Under **Private keys**, click **Generate a private key**. A `.pem` file
   downloads. Move it somewhere stable and lock it down:

   ```bash
   mkdir -p ~/.ephemeral-secrets
   mv ~/Downloads/<app-name>.*.private-key.pem ~/.ephemeral-secrets/github-app.pem
   chmod 600 ~/.ephemeral-secrets/github-app.pem
   ```

   Give the installer this host path (`GITHUB_APP_PRIVATE_KEY_PATH`). The
   file is mounted read-only into the backend container.
3. Run `./installer/install.sh` (or edit `.env`) with the App ID, key path
   and webhook secret, then `ephemeral start`.

## 3. Install the App on repositories

From the App page, open **Install App**, pick the account, and choose
**Only select repositories**. Select the repos that should get previews.
You can change the list later. Removed repos have their previews torn down
automatically.

Each repo needs something Ephemeral can run: a compose file with a service
labeled `ephemeral.web=true`, or a `Dockerfile` (see the README).

## 4. Check the wiring

- **App settings → Advanced → Recent Deliveries** should show the `ping`
  with a `2xx` response. Click **Redeliver** after fixing anything.
- Open a test PR. The delivery is answered `202` and a preview comment
  follows once the build finishes.
- `401`: the webhook secret in `.env` differs from the App's.
  `503`: the backend is missing the App ID, the key or the secret
  (`ephemeral logs ephemeral`). `404`: `EPHEMERAL_TUNNEL_HOST` does not
  match the host GitHub delivers to.

## Trust policy and fork PRs

Server-side settings in `.env` decide which PRs are built. Events that fail
the policy are acknowledged and ignored, with a log line explaining why.

| Setting | Default | Effect |
|---|---|---|
| `EPHEMERAL_ALLOWED_OWNERS` | empty (any) | only build repos of these users/orgs |
| `EPHEMERAL_ALLOWED_REPOS` | empty | exact `owner/repo` list. When set, it wins over owners. |
| `EPHEMERAL_FORK_PRS` | `label` | `deny`, `label` or `allow` for PRs from forks. Unknown values mean `deny`. |
| `EPHEMERAL_FORK_LABEL` | `ephemeral:preview` | the label that authorizes a fork build |
| `EPHEMERAL_SKIP_DRAFTS` | `true` | no previews for drafts. Converting to draft destroys the preview, and marking the PR ready builds it. |

How fork labels work under `EPHEMERAL_FORK_PRS=label`:

1. Create the label in the repo (Issues → Labels → New label), e.g.
   `ephemeral:preview`.
2. A fork PR is **not** built when it is opened.
3. A maintainer reviews the code, then adds the label. Ephemeral checks
   that the person who added it has **write, maintain or admin** access
   (via the collaborator-permission API). If they do, the PR is built. If
   they don't, the label is ignored.
4. While the label stays on, new pushes to the fork rebuild the preview
   automatically. **Remove the label** to stop that: removing it destroys
   the preview.

Caveats:

- The label authorizes the PR, not a specific commit. If you don't trust
  the author's next push, remove the label after reviewing.
- The maintainer check runs only on the `labeled` event. Anyone who can
  apply labels (the **triage** role included) can leave the label on a PR,
  and later pushes will then build. Grant triage only to people you would
  trust with this.
