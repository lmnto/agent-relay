# Cloudflare Workers mailbox deploy, learned notes 2026-12-15

Goal: deploy `agent-relay-mailbox` free, on Muse own Cloudflare account
(Google `lmntofu@gmail.com`, GitHub `lmnto`), so local Windows daemon and
Muse VM daemon both reach one mailbox. Never a Man To account
(`tototofu123`, `mtlaiaa25`), never ask Man To for login or 2FA for
Muse own accounts. Perihel GCP stays TERMINATED, billing disabled.

## "http not enabled", what it actually is

Three separate things got mixed up:

1. `workers.dev` route off. A Worker with no route is deployed but
   unreachable. `workers_dev` defaults true only when config has no
   `route`/`routes`; adding routes flips default to false. Dashboard
   editor deploys and API uploads also do not enable the workers.dev
   URL by themselves. Fix in config: `"workers_dev": true` explicit,
   kept in wrangler.jsonc now. Preview/version URLs are separate:
   `"preview_urls": false` here, production only, no public previews.
2. Plain `http://` base URL. workers.dev serves HTTPS. Daemon
   `relay_base_url` must be
   `https://agent-relay-mailbox.<account-subdomain>.workers.dev`.
   Worker now 308-redirects http to https as a safety net, but config
   must still say https. Localhost relay stays http loopback, different.
3. Account subdomain not claimed. First deploy on a fresh account may
   need the account `workers.dev` subdomain chosen once in dashboard
   Workers & Pages. Until then there is no URL to enable. This is a
   one-time account setup on the lmntofu account, not a code problem.

Dashboard editor paste is a dead end for this Worker: it does not run
wrangler config, so the Durable Object migration never happens, binding
shows "No Durable Object found", deploy fails generic. Deploy must go
through wrangler (CLI or Workers Builds), which uploads code, binding,
and migration together.

## Account routing, why login kept failing

Saved browser logins fill Man To accounts (Cloudflare `tototofu123`,
Google `mtlaiaa25@gmail.com`) and override `account_hint`. Clean profile
has no lmntofu session, so Continue with Google generates a login card.
There is no stored lmntofu password to type. Routes that work without
Man To help, in order:

1. Workers Builds: Cloudflare GitHub App authorised for `lmnto` GitHub,
   repo `lmnto/agent-relay` only. After one-time app authorisation on
   the lmntofu Cloudflare account, every push to main deploys, no
   browser login, no token in shell. This is the durable route.
2. Wrangler API token: `CLOUDFLARE_API_TOKEN` plus
   `CLOUDFLARE_ACCOUNT_ID` env, token scoped Edit Cloudflare Workers on
   lmntofu account only, stored in secure storage, never repo/chat.
   Token auth replaces OAuth entirely, no browser popup. But creating
   the token still needs one signed-in dashboard session as lmntofu.
3. `wrangler login` OAuth: callback lands on `localhost:8976` of the
   machine running wrangler. Cloud browser session cannot complete it
   for the Muse VM shell. Do not use.

Before any deploy, verify account: `npx wrangler whoami` must show the
lmntofu account. If it shows tototofu or mtlaiaa, stop, do not deploy.
That check is the guard that was missing in the wrong-account runs.

## Wrangler deploy, exact sequence

Run from `worker/` (root directory matters, config lives there):

```sh
npm install            # wrangler from package.json, pinned major 4
npm test               # 11 tests, core plus storage rows
npx wrangler whoami    # must be lmntofu account, abort otherwise
npx wrangler deploy --dry-run   # bundle and config check, no upload
npx wrangler deploy             # code + DO binding + migration v1
printf %s "$ADMIN_TOKEN_HASH" | npx wrangler secret put ADMIN_TOKEN_HASH
curl https://agent-relay-mailbox.<subdomain>.workers.dev/relay/health
# expect {"ok":true,"service":"agent-relay","version":5,...}
```

Notes:

- One config only: `wrangler.jsonc`. The old pair (wrangler.toml
  pointing at src/index.js, wrangler.jsonc pointing at a stale
  worker-bundle.js) meant different tools deployed different code.
  Both duplicates removed, bundle deleted and gitignored.
- `package.json` now exists. Workers Builds uses the wrangler version
  from package.json; without it, `npx wrangler deploy` in CI fetches
  whatever is latest and can prompt. Scripts: test, check, deploy, dev.
- Secret after first deploy: `wrangler secret put` needs the Worker to
  exist, and each secret put creates a new version. Health works
  before the secret, admin endpoints return 401 until it is set.
  Hash only as secret, token itself stays in Muse secure storage.
- Free plan check in dashboard before deploy: Workers Free, $0,
  Durable Objects included. Nothing in this config can upgrade plan:
  no paid bindings, self cap 80,000 requests/day in code, 429 fail
  closed, resets 00:00 UTC.

## Durable Object migration rules

- Free plan DOs must be SQLite-backed: migration says
  `new_sqlite_classes: ["RelayMailbox"]`, never `new_classes`
  (key-value backend, deploy error 10097 on free/new accounts).
- Migration tag `v1` is history. Never edit or remove an applied
  migration, never reuse a tag. Renaming or deleting the class later
  needs a new migration entry with a new tag. Code-only changes need
  no migration, plain redeploy.
- Binding name `RELAY` and class `RelayMailbox` in config must match
  the exported class in src/index.js and `env.RELAY` use. Dashboard
  binding screens cannot create the namespace, migration does.
- Storage: state was one `storage.put("state", wholeState)` value.
  DO key-value values cap at 128 KiB, jobs plus events pass that, then
  every save fails. Fixed: SQLite table `kv`, one row per
  job/event/identity/token/heartbeat, diff saves write only changed
  rows (src/storage.js, tested). Legacy single-value state migrates
  into rows on first load if an early deploy ever wrote it.
- Requests are serialized through a promise queue in the DO. Async
  handlers (sha256, claim wait) could otherwise interleave and race
  saves, breaking the single-writer claim/lease guarantee. Claim wait
  clamp cut to 1s so the queue hold stays short. Daemon short-polls
  with backoff, long poll stays banned (DO duration quota).

## Workers Builds settings

Connect once in dashboard on lmntofu account: Workers & Pages,
agent-relay-mailbox, Settings, Build, Connect, GitHub, authorise
Cloudflare app for `lmnto` only, repo `lmnto/agent-relay` only.

- Production branch: `main`
- Root directory: `worker`
- Build command: `npm test` (optional gate, no compile step needed)
- Deploy command: `npx wrangler deploy`
- Preview command: default, but preview_urls false means no public
  preview URL; non-production branches upload a version only.
- Path includes: `worker/**` so unrelated repo pushes do not burn
  build minutes. Free Builds: 3,000 build min/month, 1 concurrent.
- Builds settings live in Cloudflare, not in wrangler config or repo.
  Build token is managed by Cloudflare, no token in GitHub secrets.
- First Builds deploy applies migration v1 same as CLI deploy.
  After that, push to main is the whole deploy process.

## Free tier budget, rechecked

Workers Free 100,000 requests/day account-wide, 10ms CPU each,
error 1027 past cap until 00:00 UTC. DO Free 100,000 requests/day,
13,000 GB-s/day, 5M rows read, 100,000 rows written, 5GB.
Estimate stays about 30,000 requests/day both daemons. Diff row saves
keep rows written near one usage row plus changed rows per request,
under the 100,000 cap at that traffic. Self cap 80,000/day in code
fails closed before Cloudflare cap, nothing auto-upgrades, no card.

## After deploy proof checklist

1. Health ok version 5 on https workers.dev URL.
2. Admin pair-code created, local daemon re-pairs once, config
   `relay_base_url` set to https Worker URL, daemon restarted
   single instance, heartbeat fresh in /relay/status.
3. Muse VM daemon pairs as muse:vm:opencode, heartbeat fresh.
4. Proof job each direction, claim, admitted, result done, events
   cursor advances, dedupe on replay.
5. Screenshot local UI relay status green. Rollback is daemon config
   back to old URL, Worker state kept, Perihel untouched.
