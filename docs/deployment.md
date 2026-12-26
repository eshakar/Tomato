# Deployment

**The Vercel demo is live** ([Everything on Vercel](#everything-on-vercel-demo)). The two-server deployment below is built and checked locally and in CI, but has not been carried out. [Outstanding steps](#outstanding-external-steps) lists what it needs.

There are two deployments of the same code, each on its own server, because both need ports 80 and 443:

| | Production | Evaluator |
|---|---|---|
| `TOMATO_ENV` | `production` | `evaluator` |
| `TOMATO_EVAL_ENABLED` | `false`. Production refuses to start with `true` | `true`: `/api/eval/team`, `/api/eval/providers` and `X-Tomato-Chaos` work |
| Evaluator spending | None: pool budget 0 | All evaluator teams share `TOMATO_EVAL_MONTHLY_BUDGET_INR`, INR 500 in the example |
| Env file | [infra/deploy/production.env.example](../infra/deploy/production.env.example) | [infra/deploy/evaluator.env.example](../infra/deploy/evaluator.env.example) |

Both refuse fixture mode, so each needs working Groq and Gemini keys.

## What a deployment is

`infra/compose.yaml` plus [infra/compose.deploy.yaml](../infra/compose.deploy.yaml):

- **TLS.** Caddy obtains and renews a certificate for `TOMATO_DOMAIN` (Let's Encrypt, `TOMATO_ACME_EMAIL`), redirects HTTP to HTTPS and sends HSTS for a year. Certificates live in the `caddy-data` volume. Only ports 80 and 443 are published.
- **Streaming.** `/v1/*` and `/api/refunds/*` are proxied with `flush_interval -1`, so each event leaves at once. The routes are in [infra/routes.caddy](../infra/routes.caddy), shared with the local proxy; `tests/test_proxy_routes.py` keeps the two and the native stand-in equal.
- **Private data stores.** PostgreSQL and Redis are only on the `data` network, which is `internal`: no published port and no route out. Redis needs a password.
- **Two database roles.** `migrate` runs as the owner `tomato`. Every service connects as `tomato_app`, which may read and write rows but cannot change the schema, truncate, or update or delete the ledger, audit log, refunds, prompt versions, releases and datasets (`shared/db_roles.py`, `tests/test_db_roles.py`).
- **Secrets as files.** Each secret is a file in `TOMATO_SECRETS_DIR`, mounted at `/run/secrets/<name>` only into the containers that need it, and read through `NAME_FILE` settings (`shared/config.py`). None is in an environment variable, a Compose file or `docker inspect`. `tests/test_compose.py` checks which container gets which secret.
- **Health checks.** Every container has one; `up --wait` waits for all of them, and the proxy starts only when the services behind it are healthy.
- **Admin authentication.** The admin API and console need `TOMATO_ADMIN_TOKEN`. The console exchanges it for an HttpOnly, Secure, SameSite=Strict session cookie, and changes also need the `X-Tomato-Console` header.

## First deployment

On a Linux server with Docker Engine, Compose 2.24 or newer, Git and PowerShell 7. DNS for the domain must already point at the server, and ports 80 and 443 must be open. The example is the evaluator; for production use `production` throughout.

```powershell
git clone https://github.com/eshakar/Tomato.git /opt/tomato
```

```powershell
sudo install -d -m 700 /etc/tomato/evaluator
```

```powershell
sudo cp /opt/tomato/infra/deploy/evaluator.env.example /etc/tomato/evaluator/deploy.env
```

Fill in `TOMATO_DOMAIN` and `TOMATO_ACME_EMAIL` in that file. Then, from `/opt/tomato`, make the secret files. This writes random database, Redis, admin and refund-agent secrets, keeps any that exist, and leaves the two provider keys empty:

```powershell
sudo pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action secrets
```

Put each provider key in its file without echoing it. Paste, press Enter, then Ctrl+D:

```powershell
sudo install -m 444 /dev/stdin /etc/tomato/evaluator/secrets/groq_api_key
```

```powershell
sudo install -m 444 /dev/stdin /etc/tomato/evaluator/secrets/gemini_api_key
```

Check the settings, then start. `up` builds images tagged with the commit, runs migrations as the owner, grants the application role, and waits for every health check:

```powershell
sudo pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action check
```

```powershell
sudo pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action up
```

Keep the image tag it prints. From any computer, check the public address. `-Stream` sends one small paid request, charged to the evaluator pool:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\public-smoke.ps1 -BaseUrl https://<evaluator domain> -Hooks on -Stream
```

For production, use `-Hooks off` and no `-Stream`. The same check runs from GitHub: Actions, **Deployment check**, Run workflow. It uses no repository secrets.

Then rerun the public contract suite and the black-box evaluator. Both need the admin token from `/etc/tomato/<kind>/secrets/admin_token`, so run them from a computer you trust, with the token in `TOMATO_ADMIN_TOKEN`. In real mode they make paid calls:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\contract.ps1 -BaseUrl https://<evaluator domain> -Hooks on
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\evaluate.ps1 -BaseUrl https://<evaluator domain> -Hooks on
```

## Web app on Vercel

Optional. Each deployment can run its web app (console, `/shop`, `/client`) on Vercel instead of its server. The server then runs everything else and serves only the API.

| | Server | Vercel |
|---|---|---|
| Runs | gateway, control, refund agent, both workers, PostgreSQL, Redis, Caddy | the Next.js web app only |
| Domain | `TOMATO_DOMAIN`, such as `api.example.com` | the Vercel domain, such as `tomato.example.com` |
| Set | `TOMATO_WEB_ORIGIN=https://<the Vercel domain>` in the env file | `TOMATO_API_ORIGIN=https://<TOMATO_DOMAIN>` in the project |

How it fits together:

- **One origin for the browser.** The web app calls `/api` and `/v1` on its own domain, and Vercel forwards them to `TOMATO_API_ORIGIN` ([web-tomato/next.config.ts](../web-tomato/next.config.ts)). So the HttpOnly session cookies stay first-party and nothing changes in the browser code.
- **No caching of API answers.** [web-tomato/vercel.json](../web-tomato/vercel.json) turns rewrite caching off for `/api` and `/v1`, and the server adds `Cache-Control: no-store` to any API answer without its own. Vercel caches forwarded answers by default for projects made after 6 April 2026 ([Vercel docs](https://vercel.com/docs/routing/rewrites)).
- **The server.** With `TOMATO_WEB_ORIGIN` set, `scripts/deploy.ps1` adds [infra/compose.api-only.yaml](../infra/compose.api-only.yaml): the `web` container is not started, and Caddy uses [infra/Caddyfile.api](../infra/Caddyfile.api), the same API routes with TLS, and sends any other path to the Vercel domain with a 308.
- **SDK clients and the evaluator** use `https://<TOMATO_DOMAIN>` directly. Vercel stops a forwarded request that sends nothing for 120 seconds ([Vercel limits](https://vercel.com/docs/limits)), and its docs do not say whether it passes server-sent events on at once. Going direct avoids both.
- **Security headers.** The same `nosniff`, `no-referrer`, `DENY` and HSTS headers are set in `vercel.json` for the pages.

### Setting it up

1. Deploy the server as in [First deployment](#first-deployment), with `TOMATO_WEB_ORIGIN` filled in before `-Action up`. `-Action check` refuses an origin with a path or a trailing slash, or one equal to `TOMATO_DOMAIN`.
2. In Vercel, import the GitHub repository and set **Root Directory** to `web-tomato`. Vercel reads the Node version from `engines.node` (24), and `vercel.json` sets the install and build commands. The install command names the pnpm version itself: on the first try Vercel did not find `packageManager` in this folder, and its own pnpm could not read the lockfile.
3. Add these environment variables to the project, for Production and Preview: `TOMATO_API_ORIGIN=https://<TOMATO_DOMAIN>`. The build stops if `TOMATO_API_ORIGIN` is missing. No secret goes to Vercel: the web app holds none.
4. Add the web domain to the Vercel project, then deploy.
5. Check, from your own machine: `/api/health` on the Vercel domain answers with `Cache-Control: no-store`, signing in on `/client` and `/shop` works, and the refund chat on `/shop` streams. These are the parts Vercel's forwarding must carry, and they were only tested locally through Next.js's own forwarding.

The evaluator deployment needs its own Vercel project, pointing at its own server.

## Everything on Vercel (demo)

For showing the platform without a server. It is not meant to run all month: see the limits below. [vercel.json](../vercel.json) at the top of the repository describes one Vercel project:

| Part | Runs as |
|---|---|
| Web app | a Next.js service |
| Gateway, control API, refund agent | container services from [python-tomato/Dockerfile](../python-tomato/Dockerfile), started by [vercel.sh](../python-tomato/vercel.sh) |
| Trace worker and eval worker | one daemon with 1 GiB, **off** until you turn it on |
| PostgreSQL and Redis | hosted elsewhere, such as Neon and Upstash |

Vercel Services, container images and Daemons are all in beta.

What differs from a server:

- **Paused between requests.** Vercel pauses an API process when its last request ends. So the gateway finishes its ledger, cache and trace work before a reply ends (`TOMATO_FINISH_BEFORE_REPLY`), reads each key from the database every time, and has shadow traffic off. The status page asks the gateway and refund agent directly, because a paused process sends no heartbeats.
- **Secrets.** Everything in a Vercel project is given all of its variables. `vercel.sh` drops those a part may not have before it starts, so the refund agent's process never holds a provider key. The web app cannot be limited this way: it does not read the secrets, but they are in its environment. Use separate provider keys for the demo, with a spending limit at the provider.
- **Always real, and open to evaluators.** It runs as `evaluator` with real providers and the hooks on, so anyone can make a 24-hour team and chat costs money. All those teams share INR 200 a month (`TOMATO_EVAL_MONTHLY_BUDGET_INR` in `vercel.sh`). To close it, set `TOMATO_ENV=production` and `TOMATO_EVAL_ENABLED=false` there.

### Setting up the demo

1. Make a PostgreSQL 17 database near `iad1` (Washington, D.C.) and a Redis database with TLS. Make them at the provider, not through a Vercel integration: an integration would put the database owner's address in the project.
2. Put the database owner's **direct** address (not the pooled one) in `.local\vercel\database-url` and the `rediss://` address in `.local\vercel\redis-url`. Git ignores this folder.
3. Run the setup. It applies the migrations, makes the services' limited role and the refund agent's team, and writes `.local\vercel\project.env`. It prints no secret, and keeps what it made if you run it again.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\vercel-setup.ps1
```

4. In the Vercel project's settings, import `project.env` as **Production** variables only, add `GROQ_API_KEY` and `GEMINI_API_KEY`, and remove `TOMATO_API_ORIGIN`. Previews get no secrets, so their APIs do not start.
5. Clear **Root Directory**, so that Vercel reads the top `vercel.json`, then redeploy `main`.
6. Sign in on `/` with `TOMATO_ADMIN_TOKEN` from `project.env`.

### Showing it, and stopping it

In the project, open **Daemons**, choose `workers`, and scale `iad1` to 1. Scale it back to 0 afterwards. While it is off, chat and spending still work, but traces wait in Redis, spend alerts and eval runs do not happen, and `/status` reports the workers as down.

Limits on the free plans, read on 25 December 2026: Vercel daemons get 420 GB-hours a month, about 17 days for this one ([Vercel](https://vercel.com/docs/daemons/limits)). Neon's free database runs 400 hours a month at its smallest size ([Neon](https://neon.com/docs/introduction/plans)), and the workers keep it awake. Check your Redis provider's command limit as well: the workers poll it all the time.

Migrations are not run by a deployment here. Before deploying a release with a new one, run step 3 again.

## Updates and rollback

Every migration is compatible with the release before it, and readiness accepts a newer schema, so the previous image runs on the new schema.

1. Back up: `-Action backup` writes a `pg_dump` to `/var/backups/tomato`.
2. `git pull`, then `-Action up`. Migrations run first; services restart only after they succeed.
3. To go back, `-Action rollback -To <previous tag>`. It starts the old images without building, and the release step leaves the newer schema alone (`shared/migrate.py`, `tests/test_migrate.py`).
4. Only if a migration itself must be undone: `-Action downgrade -Revision <revision>`. It takes a backup first.

## Spending

- **Per team.** Every team has a monthly budget in rupees, checked before each provider call. A call is held first and settled once (`apps/gateway/metering.py`).
- **Evaluator teams.** Whatever budget a caller asks for, all evaluator teams also share one pool. When it is used up they get 429 `budget_exceeded`, with a message naming the shared budget, until the month turns. At most `TOMATO_EVAL_MAX_TEAMS_PER_HOUR` teams can be made an hour, and each expires after `TOMATO_EVAL_TEAM_TTL_HOURS`.
- **Watching it.** `GET /api/admin/metrics/budgets` returns each team's budget and the evaluator pool: budget, spent, held, left, active and expired teams, and teams made in the last hour. The console's overview shows the same.
- **Spend alerts.** The trace worker now makes outbound HTTPS calls to the webhook addresses teams save. It is already on the `edge` network, which reaches the internet. Leave `TOMATO_WEBHOOK_ALLOW_PRIVATE` unset: a deployed environment refuses `true`, so alerts go only to public addresses.
- **At the provider.** Budgets depend on the prices in `shared/catalog.json`, which are edited by hand. Also set a monthly spending limit in the Groq and Google AI accounts whose keys you use. That is the only limit that does not depend on this code.

## Cleanup

An expired evaluator team can no longer call the gateway. Once a day, retire expired teams: this deactivates them, revokes their keys and deletes their cached answers, with an audit entry for each. Team rows, ledger and traces stay, so spending still adds up. Running it twice changes nothing.

```powershell
sudo pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action cleanup
```

From cron, for example daily at 03:00:

```
0 3 * * * cd /opt/tomato && pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action cleanup
```

To end the evaluator deployment for good: `-Action backup`, then `-Action down`, then remove `/etc/tomato/evaluator`, and revoke its two provider keys in the providers' consoles.

## Before publishing

`python -m devtools.secret_scan`, from `python-tomato`, checks every commit, the tracked files and untracked files that Git would add, for keys, tokens, passwords and files that should never be committed. It prints where and which rule, never the value. CI runs it on the full history. The last result is in [progress](progress.md).

## Outstanding external steps

These need you, and none can be done from this repository:

1. **Eligibility.** The brief's unlock time is not recorded anywhere I can read. The repository `eshakar/Tomato` was created on 2026-12-21 at 05:31:38 UTC (GitHub API). Whether that is after the unlock must be checked against the actual unlock time, not a commit date.
2. **Two servers**, one per deployment, with Docker, Compose 2.24+, Git and PowerShell 7.
3. **Two domain names**, with DNS pointing at each server, and an email address for Let's Encrypt. With the web app on Vercel, each deployment needs a second domain, or a Vercel one, and a Vercel project ([Web app on Vercel](#web-app-on-vercel)).
4. **Provider keys** for Groq and Gemini for each deployment, with a monthly spending limit set at each provider. Check Groq's rate limits for your plan first. Its pages disagree: the models page shows 1,000 requests a minute for gpt-oss-120b on the Developer plan, while the rate-limits page shows 10 a minute and 100 a day. At the lower figures, one eval comparison (96 calls) or a contract run would not fit in a day.
5. **Your authorization** to deploy and to spend money on provider calls.
6. After deploying: the public smoke, contract suite and evaluator against each public URL, and the live checks still pending from earlier phases.
