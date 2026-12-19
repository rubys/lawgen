# lawgen-campfire

Executable laws for [Campfire](https://github.com/basecamp/once-campfire) (the Rails
implementation at `b48ff19`), checked against the running app by a driver that
sends the requests a browser would and reads the SQLite database after every step.

* `export/` (45 lines of Rust) prints Roundhouse's ingested IR of the Campfire
  source (declarations: schema, models, associations, routes, filters).
* `gen/lawgen.py` turns those declarations into **756 generated laws**, a Lean
  `State` mapping, and the live route list.
* `lean/Lawgen/Hand.lean` holds **30 hand-written laws** for what Campfire says in
  comments and model code, not in declarations.
* `lean/Lawgen/Core.lean` is the evaluator; `lawcheck STEPS.jsonl` reports each law
  as violated, NOT TESTED (its hypothesis never held), or held.
* `driver/` is the driver: `lawdriver.py` (target-agnostic: state reader, SMTP sink,
  concurrent steps, settle), `campfire.py` (Campfire's vocabulary: setup, route
  sweep, a deterministic tour for the hand-written laws, then a Hypothesis-seeded
  random phase), `run.py` (one instance), `prun.py` (N instances, merged),
  `fidelity.py`, `repro.py`.
* `adapters/rails.py` says how to start the Rails app on a port against a given
  database file.
* `mutants/` has the hand-planted mutants (`mutants.py`), the mechanical sampler
  (`mech.py`), the replay-based scorer (`score.py`) and the tables (`report.py`).

## Law counts by family

| family | generated | from |
|---|---|---|
| `no_server_error` (per route) | 136 | routes |
| `auth.required` | 114 | `require_authentication` filter chain |
| `deny_bots` | 100 | `deny_bots` filter / bot-key authentication |
| `csrf` | 77 | `protect_from_forgery using: :header_only` |
| `refused.unchanged` | 77 | refusals change nothing |
| `get.readonly` | 59 | GET routes |
| `scoped.current_user` | 31 | lookups through `Current.user.<assoc>` |
| `admin.only` | 25 | `ensure_can_administer` (no record) |
| `admin.or_creator` | 19 | `ensure_can_administer` with `can_administer?(record)` |
| `scoped_find` | 11 | scoped `find` |
| `scoped.current_user.type` | 10 | STI-scoped lookups |
| `not_found` | 8 | |
| `auth.signed_out_only` | 4 | `redirect_signed_in_user_to_root` |
| `http.no_server_error` | 1 | |
| `inv.*` (schema: storage class, id freshness, timestamps, unique indexes, foreign keys, enums, normalizes) | 66 | `db/schema.rb`, models |
| `assoc.dependent` (`dependent:` options) | 12 | associations |
| touch / rich text (`messages.room.touch`, `boosts.message.touch`, `messages.body.rich_text`) | 3 | models |
| **total generated** | **756** | |
| **hand-written** (privacy, revocation, cache transparency, open rooms ×3, direct rooms ×3, message/room authorization ×5, deactivation ×3, bans ×2, credentials ×3, unread ×3, presence ×2, derived data ×2) | **30** | `Hand.lean` |

## The Rails result

Clean parallel run on rubix2: 12 instances, sweep split across them, tour, 3×50
random actions each. 4,468 steps in 99 s of wall time.
**7 violated, 16 not tested, 763 held.**

Replaying the same seeds against the unmodified app violated exactly the same 7 laws.
The replay repeated 94% of the clean run's steps (route, actor, parameters; `driver/fidelity.py`).

Violated on the unmodified app (the baseline for mutant scoring):

| law | what | triage |
|---|---|---|
| `no_server_error DELETE /rooms/opens/:id`, `… /rooms/closeds/:id` | 500 | real bug, see B1 |
| `no_server_error GET /rooms/directs/:id` | 500 | real bug, see B2 |
| `no_server_error GET /searches`, `no_server_error GET /rooms` | 500 for a user in no room | real bug, see B3 |
| `deactivated.no_shared_memberships` | a deactivated user granted a closed-room membership | real bug, see B4 |
| `no_server_error POST /users/:user_id/push_subscriptions/:push_subscription_id/test_notifications` | 500 | driver input; **excluded** (see below) |

Earlier runs also violated `no_server_error GET /users/:user_id/profile` and
`no_server_error GET /rooms/:room_id/involvement` (B5), and `open_rooms.complete.after_unban` (B6).

Not tested (16): the 9 `users.*.dependent_*` laws (no route destroys a user), 6
`auth.required` laws on the `/:bot_key/` message routes (the sweep fills
`:bot_key` with a valid key, so those requests are authenticated by the key), and the
umbrella `http.no_server_error` (replaced by the per-route laws).

### Excluded law

`no_server_error POST …/test_notifications` fired under 6 unrelated mutants in the
earlier run. The driver deliberately stores push keys no browser would produce
(`not-a-key`), so that a test notification can never reach a real push service. Sending
a test notification to such a subscription is a 500 (`ArgumentError invalid base64`).
Whether the sweep picks one of the actor's *own* subscriptions is chance, which is
why it looked flaky. It is excluded from every mutant score (`prun.EXCLUDED`). A
browser cannot reach it: `PushManager` produces valid keys. The server's acceptance of
malformed keys is noted as a minor robustness gap, not claimed as a bug.

## Harness problems found and fixed this round

None of these changed a law. Each made results nondeterministic or wrong:

1. **Rails.cache was shared across runs.** `config/environments/production.rb` sets
   `config.cache_store = :redis_cache_store` with no URL, and the Redis client
   resolves that to `localhost:6379`. Resque and Action Cable honour `REDIS_URL`; the
   cache does not. So rate-limit counters were shared by every instance, every run,
   and the machine's own Redis. Password-reset mails went missing because the
   `address` rate limit (3 per 15 minutes) had been used up by earlier runs. That is
   why `reset_token.once` was NOT TESTED before, and it cost 20 s per missing mail.
   The adapter now writes a harness-only initializer into the app copy, active only
   when `LAWGEN_HARNESS=1`, which points `Rails.cache` at the run's own redis-server.
   Campfire's test suite is unaffected. All Mac results before this fix,
   `.work/results/rails-*` and the old `.work/mutants`, were affected.
2. **Background jobs landed in later steps.** `Room#destroy_later` deletes
   memberships at once and leaves the room and messages to `Room::DestroyJob`. The
   settle check (two equal reads 0.25 s apart) could finish before the job started.
   The job's deletions then appeared in a later step and were blamed on it:
   `get.readonly GET /rooms/:id` "caught" two unrelated mutants. Settle now also
   waits until Resque has nothing queued and nothing running (the adapter's
   `jobs_idle`).
3. **File descriptors leaked in the driver.** Every anonymous request opened a
   `requests.Session` that was never closed. Late in a long run the driver got
   `EMFILE`, which showed as status 599 and violated `no_server_error`,
   `auth.required` and `deny_bots` laws on whatever route came next. The sessions are
   now closed and the fd soft limit is raised. Mutants scored before the fix whose
   steps contain a 599 were rescored.
4. **The Mac sleeps.** On AC with the lid closed it enters "Maintenance Sleep" every
   few seconds and for up to 12 minutes at a time, even with `caffeinate -s -i` held.
   Runs froze mid-step (one 853 s gap between two steps), boot timeouts fired, and
   the Mac scaling numbers are not trustworthy. All scored runs were therefore done
   on rubix2 (Ruby 4.0.9 through mise, Lean through elan, no sudo needed).

### Law over-claims fixed (earlier, in this repo's history)

* `deny_bots`: refuses requests *authenticated* by a bot key. Where
  `require_authentication` is skipped, a bot key authenticates nothing.
* Bot keys in the path (`authenticate_bot_by_path`) authenticate too.
* `http.no_server_error` split per route, so one 500 route doesn't mask the others.
* `open_rooms.complete` split. Users who were banned before are covered by
  `open_rooms.complete.after_unban`, because unban grants nothing.
  `open_rooms.complete.during` covers only rooms already open before the request:
  a room that *becomes* open grants its members in an `after_save_commit`, a second
  transaction.
* Deactivation split into `deactivated.leaves_shared_rooms` (the deactivation step)
  and `deactivated.no_shared_memberships` (any time after).
* `unread.not_poster`: a bot whose webhook fails answers "Failed to respond" in the
  same step, which rightly marks the human poster unread. The law now covers rooms
  where the step added only the poster's messages.

## Real-bug claims, with witnesses

Each was reproduced on a fresh `git clone` of `~/git/once-campfire` at `b48ff19`,
unmodified, by `driver/repro.py` (transcripts in `.work/repro-2.txt` and
`.work/repro-3.txt`). Severity is low throughout. None is a privacy or authorization breach.

**B1. `DELETE /rooms/opens/:id` and `DELETE /rooms/closeds/:id` answer 500.**
`resources :opens` / `:closeds` route `destroy` to the inherited
`RoomsController#destroy`. The subclasses redeclare `before_action :set_room,
only: %i[ show edit update ]`, which replaces the parent's `only: %i[ show destroy ]`,
so `@room` is nil: `NoMethodError (undefined method 'destroy_later' for nil)`.
Witness: admin creates an open room, then `DELETE /rooms/opens/2` returns 500 and
the room remains. No UI path: the UI deletes rooms through `DELETE /rooms/:id`.

**B2. `GET /rooms/directs/:id` answers 500.** `DirectsController` sets the room
only for `edit destroy`, and `show` is inherited: `undefined method 'id' for nil`.
Witness: `POST /rooms/directs user_ids[]=2`, then `GET /rooms/directs/2` returns 500
(`GET /rooms/2` returns 200). No UI path: nothing links to it.

**B3. A user in no room gets 500 from `GET /searches` and `GET /rooms`.**
`last_room_visited` falls back to `Current.user.rooms.original`, which is nil, and
the view calls `room_path(nil)`. `RoomsController#index` does
`redirect_to room_url(Current.user.rooms.last)`. Witness: first run, the admin turns
the only open room closed, Bo joins (no memberships), then `GET /searches`,
`GET /searches?q=hello` and `GET /rooms` all return 500, while `GET /` returns 200
(the welcome page handles this case). UI path: weak. The search button sits in a
room's composer, so a roomless user reaches it only by typing the URL or following a
bookmark.

**B4. A closed room created or revised with a deactivated user's id makes them a
member.** `Rooms::ClosedsController#grantees` is `User.where(id: grantee_ids)`, not
`.active`, so it breaks "a deactivated user is in no shared room" (`user.rb`
`deactivate`). Witness: deactivate Bo, then `POST /rooms/closeds room[name]=closed-two
user_ids[]=2` makes Bo (status deactivated) a member of room 2. UI path: a stale
form. The new and edit forms list only active users, so it takes a form loaded
before the user was deactivated, in another tab or by another admin, then submitted.

**B5. A direct-room involvement other than everything/nothing makes the user's
profile page and the room's involvement page answer 500.**
`InvolvementsController#update` stores any value. `next_involvement_for` indexes
`DIRECT_INVOLVEMENT_ORDER` (`everything nothing`), gets nil, and fails with
`undefined method '+' for nil`. Witness: `PUT /rooms/2/involvement involvement=mentions`
on a direct room, then `GET /users/me/profile` and `GET /rooms/2/involvement` return
500, persistently. No UI path: the bell only cycles everything ↔ nothing. It takes a
hand-made request, and it breaks only the requester's own pages.

**B6. A user banned while an open room is created is not in it once unbanned.**
`Rooms::Open#grant_access_to_all_users` grants `User.active`; `User#unban` is
`bans.delete_all; active!` and grants nothing. That contradicts "Rooms open to all
users on the account" (`rooms/open.rb`). Witness: ban Bo, `POST /rooms/opens
room[name]=while-banned`, unban Bo; Bo is active and not a member of room 2. UI path:
yes, entirely. The Ban and Remove-ban buttons are on the user's page, and new open
rooms come from the sidebar. One could argue this is intended. We report it against
the app's own comment.

**B7. Unbanning a deactivated user reactivates them.** `unban` sets `active!`
whatever the prior status. Witness: deactivate Bo, `DELETE /users/2/ban`; Bo's
status goes 1 → 0, with the mangled `…-deactivated-<uuid>@` address and no
memberships. No UI path: the user page hides the ban button for deactivated users.
It takes a hand-made request by an administrator.

Withdrawn: the push test-notification 500 (driver input, above) and the
password-reset rate limit (a harness leak, above).

## Mutants

Scoring (`mutants/score.py`):

* **Laws.** The 12 instances of the clean run are replayed against the mutant (same
  action seeds and sweep shards), in parallel. They stop as soon as any instance
  violates a law beyond the baseline: the 7 laws above, including the excluded one.
  Only if the replay finds nothing does a short fresh search run (new seeds, 40
  actions per instance, no sweep).
* **Tests.** Campfire's `bin/rails test` (unit + integration, 924 runs) in separate
  slots. The unmodified suite passed 3 times out of 3 on rubix2 with 0 failures, so no
  test is treated as flaky.
* **Outcomes.** A mutant is not viable if the app boots in no law instance or every
  test fails or errors. A harness crash or timeout is never a catch.

**System tests are left out.** On the Mac with parallel workers, 30 of 92 failed on
the unmodified app, all at sign-in (`system_test_helper.rb:9`, "a.btn" not found).
With one worker, 6 of 92 still failed on the unmodified app (3 presence timeouts, a
sidebar-reload wait, a custom-emoji menu, one sign-in), and the run took 229 s. A
baseline that fails differently from run to run can't classify single mutant runs,
and rubix2 has no browser.

### Hand-planted (29)

The 28 earlier mutants plus `csrf-skipped-messages`.

HAND_TABLE

### Mechanical (150, unbiased sample)

`mutants/mech.py` adapts `caracal/bench/ruby_mutants.py`: same 15 operators, same
rules for code versus strings/comments. It found 416 candidate single-operator
mutants in `app/**/*.rb`, excluding `app/models/import/**`. A uniform random sample of
150 (seed 1) gave 92 in models, 29 in controllers, 25 in helpers and 4 in channels.

MECH_TABLE

## Parallel scaling

The same per-instance budget at every N: no sweep, the tour, 3×50 random actions,
about 250–275 steps per instance.

rubix2 (16 cores, 30 GB):

| N | steps | wall | steps/s | load (1-min mean) | Rails RSS |
|---|---|---|---|---|---|
| 1 | 265 | 67 s | 3.9 | 0.2 | 0.4 GB |
| 4 | 1,098 | 72 s | 15.2 | 0.4 | 1.7 GB |
| 8 | 2,194 | 74 s | 29.9 | 1.7 | 3.5 GB |
| 12 | 3,221 | 75 s | 43.1 | 3.0 | 5.2 GB |
| 16 | 4,255 | 77 s | 55.2 | 4.7 | 6.9 GB |
| 24 | 6,093 | 81 s | 75.1 | 5.5 | 9.9 GB |
| 32 | 8,505 | 87 s | 97.4 | 13.1 | 13.8 GB |

Throughput scales almost linearly to 32, because each instance is latency-bound
(about 0.25–0.3 s per step: the request, then settle reads 0.25 s apart). The knee is
in resources, not throughput: at 32 the load reaches the core count and available
memory drops to 7.6 GB. Scoring used **2 law lanes × 12 instances (24) plus 2
test lanes × 4 workers**. That ran at a load of about 16–18 while the test lanes were
busy, which is past the "headroom" mark. It was acceptable on a server and would not
be on a workstation.

The Mac (16 cores, 48 GB): N=1 1.6–2.4, N=4 6.8, N=8 12.3 steps/s (load 3.3). An
N=8 full clean run gave 3,328 steps in 170 s (19.6 steps/s). N=12 collapsed (3.6
steps/s) and on retry failed to boot. The power log shows both coincided with the
Mac's maintenance sleep, so these numbers measure the sleep, not contention. On the
Mac, N=8 is where a run reliably finished, and a load of 3–5 leaves the workstation usable.

## Cost

* Wall clock: from 18:05 to TBD (this round), of which TBD of machine time on rubix2.
  The earlier, stalled agent's work isn't counted.
* CPU: a clean run is about 99 s × load 1.8 ≈ 3 CPU-minutes. A mutant is 40–150 s
  at 12 instances, about 1–3 CPU-minutes for laws, plus 15–25 s × 4 workers for
  `bin/rails test`. The whole scoring phase is TBD.
* Agent tokens: not measured. A rough guess for this round is 1–2 million tokens
  processed (mostly re-read context) and about 60–80 thousand generated. Treat it as
  an order of magnitude.

## Not covered

* Laws aren't driven through a browser. No JavaScript, Turbo Stream broadcasts or
  Action Cable message content: only presence connect/disconnect is driven.
* Imports (`app/models/import/**`), file uploads beyond a 1×1 PNG emoji, video
  transcoding, link unfurling (outbound HTTP), real push delivery and webhooks to
  live endpoints.
* User destruction, so the 9 `users.*.dependent_*` laws are untested.
* Email verification (it is off in the seed account) and email-address changes beyond
  the sweep's refusals.
* The `/:bot_key/` routes' `auth.required` laws (the sweep always sends a valid key there).
* Views: mechanical mutants were drawn from `.rb` only.
* Campfire's system tests, see above.
* Cross-implementation runs. Only the Rails target was run this round.

## Lines of code

| piece | lines |
|---|---|
| `export/src/main.rs` (Roundhouse IR export) | 45 |
| `gen/lawgen.py` (generator) | 999 |
| `lean/Lawgen/Core.lean` + `Main.lean` (evaluator) | 543 |
| `lean/Lawgen/Hand.lean` (30 hand-written laws) | 433 |
| `lean/Lawgen/App.lean` (generated, not committed) | 3,447 |
| `driver/lawdriver.py` (target-agnostic driver core) | LAWDRIVER |
| `driver/campfire.py` (Campfire vocabulary) | CAMPFIRE |
| `driver/run.py`, `prun.py`, `fidelity.py`, `repro.py` | RUNNERS |
| `adapters/rails.py` | ADAPTER |
| `mutants/` (hand list, sampler, scorer, report) | MUTANTS |
| `check.sh` | 52 |

## What a port needs

The laws, the State mapping and the driver are target-agnostic: they speak HTTP and
read SQLite. A port (another implementation of Campfire) needs:

1. **An adapter** (`adapters/<name>.py`, about 150 lines like `rails.py`) that can:
   * start the app on a port against a given SQLite file;
   * optionally start a second instance with response caching off (for
     `cache.transparent`);
   * point background jobs and caches at a per-run Redis, or say there are none;
   * report the database path;
   * optionally provide `jobs_idle()`, so settle knows background work has finished.
2. **Campfire's schema and routes.** The port must use the same table and column names
   and storage classes (the mapping reads raw columns), the same routes and form field
   names, the same signed-cookie session format (`session_token`), the same SMTP mail
   links, and `<meta name="current-user-id">` plus the room links and unread classes
   the extractors read.
3. **Nothing else.** The declarations always come from the pristine Rails source.
   `check.sh TARGET APP_DIR` builds and runs everything. Expect law over-claims, which
   a port will surface as Rails did. Triage each against the Rails behaviour before
   calling it a port bug.
