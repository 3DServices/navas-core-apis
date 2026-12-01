# Deploying navas-core-apis

**Every push to `main` goes live on the NAVAS server** (navas-core-server,
165.232.128.208, supervisor program `narvas-apis`, `/var/www/Frontend_API`).
Nobody copies files to the server by hand any more: the next push to `main`
would overwrite them, and anything that is not in `main` will be lost.

## What happens on a push

`.github/workflows/deploy-navas.yml` runs two jobs.

1. **Check** (GitHub runner, Python 3.12, the same as the server):
   - compiles every file;
   - lints for syntax-level errors with ruff `E9,F63,F7`. A failure here stops the deploy.
   - reports undefined names (`F821`) as annotations but does not block.
2. **Deploy**: SSHes to the server with a key that can run only
   `deploy <sha>` or `status` (see `navas-api-deploy-gate`). The server then
   runs `navas-api-deploy`, which:
   - fetches `main` from GitHub itself and refuses any commit not on `main`;
   - skips the commit if it, or a newer one, is already live;
   - boots the commit on `127.0.0.1:4547` with the production `.env` and all
     background jobs off, and waits for `/metrics/health`. A missing package,
     a missing env var or an import error stops the deploy here, before
     production is touched;
   - snapshots the live tree to `/var/backups/navas-api/` (the last 10 are kept);
   - rsyncs the new tree in. It never writes or deletes `.env`, `reports-cdn/`,
     `uploads/`, `database/knowledge/uploads/`, `endpoints-old/` or `*.bak*`;
   - sends HUP to gunicorn, so new workers start while old ones finish their
     requests. There is no downtime;
   - waits for every old worker to go and for 10 s of steady health on `:4545`.
     **If anything fails it restores the snapshot and restarts the program on
     its own**, and the job goes red.

A deploy takes about 20 s. Pushes made during a deploy queue up, and only
the newest one is deployed.

## What is still manual

- **Database migrations are not run.** When a deploy adds files under
  `database/migrations/` or a `run_migration_*.py`, the job shows a warning
  naming them. Apply them on the server as before, ideally **before** merging
  code that needs them.
- **New Python packages are not installed.** The API runs on the server's
  system Python, which other apps share. If you add a package, install it on
  the server first (`pip install --break-system-packages --no-deps <pkg>==<ver>`).
  Otherwise preflight fails and the deploy stops; production stays as it was.

## On the server

```bash
navas-api-deploy status            # what is live, and the last 10 deploys
navas-api-deploy check main        # everything except the swap: fetch, compile, preflight
navas-api-deploy deploy main       # deploy by hand (same path as CI)
navas-api-deploy rollback          # put back the tree from before the last deploy
```

Logs:
- each CI run: `/var/lib/navas-api-deploy/runs/`
- history: `/var/lib/navas-api-deploy/history.log`
- the last preflight boot: `/var/lib/navas-api-deploy/preflight.log`

After a `rollback`, the next push to `main` deploys again, so fix forward
(or revert on `main`).

## Setup (already done on the server)

- Scripts: `deploy/navas-api-deploy` and `deploy/navas-api-deploy-gate` are
  installed to `/usr/local/sbin/` (mode 755). They are **not** updated by
  deploys. After changing either one, copy it there by hand.
- Key: root's `authorized_keys` has the CI key behind a forced command:
  `restrict,command="/usr/local/sbin/navas-api-deploy-gate" ssh-ed25519 … navas-api-ci-deploy`
- GitHub: the private half of that key is the repository secret
  `NAVAS_DEPLOY_SSH_KEY`. To rotate it, generate a new key, replace that
  `authorized_keys` line, then update the secret.
- To pause auto-deploy: disable the workflow in the repository's Actions tab.
  Or comment out the `navas-api-ci-deploy` line in `authorized_keys`; jobs
  then fail, and nothing on the server changes.

The server fetches `main` anonymously over HTTPS, which works because the
repository is public. If it is ever made private, give the server a
read-only deploy key and set `NAVAS_REPO_URL` in `navas-api-deploy`.
