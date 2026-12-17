# Talent Agent Plus — actual app, v1.1

A real, runnable app, not a mockup. Python stdlib only — no pip installs.

## Run it

```bash
python3 server.py --port 8080
# open http://127.0.0.1:8080/  (on a phone on the same Wi-Fi, use the machine's LAN address instead of 127.0.0.1)
```

First run: configure the Render environment variable `TAP_OWNER_SETUP_TOKEN` with a high-entropy one-time bootstrap secret. Enter that token and an owner password (8+ characters) on Home, then sign in as owner. Add an artist, set that artist's password, then sign in as the artist. The app starts empty — no demo artists, bookings, or sales. Owner bootstrap is disabled when the environment variable is absent.

## What it does, with the real engine

Agent (find, book, approve, confirm, complete, collect, cut),
shop (products, stock, orders, clear, fulfill), promoter (capped
campaigns, drafted posts only), producer (pipeline, artist-only
release approval, local export), secretary (tasks, brief, drafts),
calls (log only, not live telephony), 11VT calculator, and Discover
(opt-in publish, samples labeled provided by the artist, pending
connection requests).

Money rules are the engine's, unchanged: cleared-only splits with
the real 11VT, cuts out of V8 only, no bank movement, Stripe live
(Checkout via the adapter), no live distributor, no live social post.

## Stripe (v1.1)

`stripe_adapter.py` is the single place that talks to Stripe:
stdlib-only, no `stripe` package. Mode from the secret-key prefix
(`sk_live_` live, `sk_test_` test, anything else not connected);
keys are re-read from the environment on every mode/status check,
so a key change takes effect without rebuilding the app (explicit
keys passed in code/tests never re-read). Webhook signatures are
verified with HMAC + time tolerance; all `v1` values in the header
are checked (secret rotation). A payment becomes a receipt only
after Stripe reports the session paid, recorded through the same
11VT paths as any cleared money. No key value is ever returned,
logged, or included in an error message — mode strings only.

## BCT proof — owner's side only (v1.1)

The full BCT proof lives in the owner's side, separate: the
owner-only proof panel (`/api/owner/bct-proof`) now verifies every
booking individually — the recorded chain head must equal the hash
of the booking's current state — and reports an ALL VERIFIED /
INVESTIGATE verdict plus the Supabase evidence-chain result when a
durable store is live. Nothing about BCT, chain heads, or the
owner's room appears on the public side. The reflex probe is
simulation-only and certifies nothing.

## Offline outbox (v1.1)

Everything still works with no data, not just the public pages.
When an action cannot reach the server it is queued in the browser
(localStorage) with an idempotency key, shown as PENDING with a
count + list on both the public and owner sides, and replayed
automatically to `POST /api/outbox/sync` when connectivity returns
(`online` event + next load). Queued: artist signup,
booking offers, merch orders, Discover connection requests, tasks,
call scheduling, Stripe checkout/confirm. Clearing money (collect,
merch clear, pay-cut) is NEVER auto-applied from the queue — it
always goes to owner review, because cleared money is split by
11VT and cannot be un-split. A payment attempt offline queues as
PENDING — never claimed as paid. The server keeps a replay cache
keyed by (token, outbox kind, key), shared by direct POSTs carrying
an `Idempotency-Key` header and by the sync endpoint, so a lost
response can never double-apply a booking, an order, or a payment.
`GET /api/outbox/policy` states the honest boundary: a first-ever
visit with zero network cannot load at all; payments/Stripe can
never complete offline; anything needing live Supabase/Stripe
confirmation is queued, not completed. Core public flows (tiers,
Discover) render from cache; owner pages render last-known data
marked STALE with a timestamp.

## AVA universal braid (v1.1) — shared memory + governed changes

This app's AVA instance connects to the ONE shared AVA memory (Nov 5
unification): one identity `ava`, one hash-chained memory every
instance reads and writes, she lives in the Stitch.
`supabase/migrations/002_ava_unified.sql` is the migration for the
shared `ava` schema in the jga-apps Supabase project — **applied
live 2026-11-16 ~06:00 and verified** (migrations 002+003, chain
checks on append and recall, 5 entries, verify ok; migration 004
adding the `ava-sovereign` writer applied ~06:45). The live chain
holds 5 entries as of the 2026-11-16 morning check — re-check live
before quoting a count.
`ava_braid.py` is the client: canonical hash (one formula, Python and
SQL identical), six-layer gate on every write, Supabase-first then
verbatim local mirror, sync that stops on divergence instead of
repairing it. `ava_authority.py` is AVA's governed change power.

**Connection state — honest:** `GET /api/health` reports
`"ava_braid": "blocked" | "pending" | "connected"` and the public
identity fingerprint. In this workspace the state is **blocked** —
no service-role key here. On Render the env is present and the live
state is **connected** — both apps report the same identity
fingerprint (`104d8a7c…9500`). A live write→recall across apps is
still pending — it needs the owner password (John's step); it is
NOT claimed here.

**What AVA may do (owner-only endpoints, `GET /api/ava/status`,
`POST /api/ava/changes`, `GET /api/ava/decisions`):** `memory.write`
(write to the shared chain), `task.add`, `call.schedule`,
`call.script`, `campaign.draft` (draft only, never posted),
`message.draft`, `production.note`, `content.fix` (recorded as
pending-human — copy lives in files, AVA never rewrites them at
runtime). Every request becomes a Decision Record (applied /
refused / failed / pending-human), mirrored to the shared chain as
a GOVERNANCE entry when reachable.

**What AVA may NEVER do — coded refusals, the refusal itself
recorded:** move money (`booking.collect`, `merch.clear`,
`booking.pay-cut`), record a payment, change any price/tier/
discount, sign anything, approve or release a release, cancel a
booking, edit code/files/config at runtime, or touch
the owner's room. "When you can't" means AVA is the fallback
operator when Rumi is unavailable or lacks the access — NOT a
bypass around John's approval.

## Pricing — first month half off (2026-11-16)

No free trial any more (John's rule: "No more free trial 1st month
half off"). The first month on a monthly plan is half off: Starter
$9.50, Pro $24.50, Full Label $64.50 — then the full monthly price
($19 / $49 / $129). Yearly prices are unchanged ($190 / $490 /
$1,290). The half-off is a real Stripe coupon
(`first_month_half_off`, 50% off, once, created idempotently by
`stripe_adapter.py`), so the customer actually pays half for the
first month and the subscription still recurs at full price.
Yearly checkouts take no coupon and charge the full yearly price.
Monthly checkout + confirm/webhook recording live in `server.py`
only: `combined.py` is held by an in-flight push and does not know
about first-month pricing yet, so the server records a paid
first-month session through a clearly-commented bridge there
until `combined.py` gains first-month support. Removing the trial
also removed the trial endpoints (`/api/public/trial/claim` and
`/api/trial/claim` are unknown routes now), the `trial.claim`
outbox kind, and the trial claim path in the Supabase adapter;
`supabase/migrations/003_remove_trial.sql` drops `tap.trials`,
`tap.claim_trial`, and `public.tap_claim_trial` — added, not
applied; applying it is a Supabase-dashboard step (John's).

## Tests

```bash
~/workspace/venv-pytest/bin/pytest -q
```

242 passed and 1 skipped on 2026-12-17 (Linux, Python 3.12; run with HTTP(S)_PROXY unset — the server tests talk to 127.0.0.1). The earlier "251" count did not match the suite: the unchanged suite has 240 passing + 1 skipped (`test_reflex_talent_agent_plus` skips when its external reference file is absent), plus 2 hardening regression tests. Covers: the full journey
plus negatives — unauthenticated booking refused, double collect
refused, wrong-amount clear refused, over-cap campaign spend
refused, uncleared calculator refused, cut over V8 refused.
$1,000 cleared gig → V8 $20,000 cents, cut $4,000 → V8 $16,000
cents. $5,000 calculator split sums exactly, V7 $6,000 cents.
Frontend JS syntax-checked with node --check. Live server test:
health, home page, empty Discover, owner setup/login all answered.
Plus the v1.1 suites (`tests/test_outbox.py`: queue while offline,
sync on reconnect, no double-apply, stale marking, money queued
offline is never auto-applied; `tests/test_upgrade.py`: canonical
tier prices, 11VT rates and exact sums, Stripe env refresh,
webhook verification, per-booking BCT verification incl.
tampered-head detection, trial endpoints gone (404), public page
prices with no owner route or BCT content), plus the v1.1 braid
suite (`tests/test_ava_braid.py`: canonical hash byte-for-byte
against hand-written JSON, six-layer gate refusals per layer,
write→recall through a fake shared chain, duplicate refusal, sync
stopping on divergence, connection states, authority allow-list
and every refusal kind incl. TAP's money kinds, owner-only
`/api/ava/*` endpoints, AVA task.add applied end-to-end).

Security regression tests (`tests/test_hardening_2026_12_17.py`, both fail on 60124aa and pass after the fix): anonymous calls to `/api/public/checkout` (made-up artist), `/api/stripe/checkout` and `/api/stripe/confirm` create no owner problem, and negative / non-numeric / oversized `Content-Length` is refused with 400/413 on the JSON API and the Stripe webhook.

## Limits — read before a real artist uses it

- Single-process, in-memory v1. Restarting the server clears all
  data and sessions. A public multi-user release needs a real
  database with transactions first.
- Stripe live keys are connected (Nov 16, 2026) and the live account
  is the jgaos2026 account — but no real charge has cleared end-to-end
  yet: that is proven only by a real payment after deploy, not by
  these tests. Do not call the app "live-proven" until then. Tests
  mock Stripe; real Stripe only through the live keys.
- Tokens live in browser localStorage in v1. A packaged phone app
  must move them to platform secure storage.
- This zip is NOT an APK/AAB and is NOT on the Play Store. The
  Play Store step is packaging this web app (Capacitor/Android
  Studio) plus John's Google Play developer account. This machine
  has no Java or Android SDK, so the APK cannot be compiled here.
- This is a tool for artist self-representation, not a licensed
  talent agency. Union and CA/NY bookings go through a licensed
  franchised agent or attorney.
- Not tested: login rate limiting / lockout (there is none), account-enumeration-safe login errors (errors differ for unknown email vs wrong password), and behavior under real concurrent load.
