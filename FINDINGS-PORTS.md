# The Campfire laws against two other implementations

A quick run, 2026-12-19, of the existing 786 laws (unchanged) against the Rust port and
Roundhouse's Spinel build, each compared with a run against the Rails revision it was
built from. Same budget as the Rails reference in README.md: 12 instances,
`--examples 3 --spe 50 --seed0 1`, the sweep split across instances, on rubix2.

A **finding** is a law that holds on the reference Rails and is violated on the target
(`driver/compare.py REF TARGET`).

## Summary

| target | built / ran | target revision | reference Rails | violated | not tested | held | findings | port bugs after triage |
|---|---|---|---|---|---|---|---|---|
| Rust port | yes / yes | once-campfire-rust `6dae2fd` | upstream `90b3300` (the port's `reference/` submodule, also verification `bin/seed`) | 137 (ref 139) | 26 | 623 | 2 | 1 (low) |
| Spinel (Roundhouse) | **no** | — | upstream `c8f74a0` (Roundhouse CI's `CAMPFIRE_SHA`), run, 135 / 26 / 625 | — | — | — | — | — |

The violated counts are high on both sides because the laws were generated from
`b48ff19`, which is 540 commits past `90b3300`. Those commits added custom emoji,
imports, email verification and password resets, and changed bot handling. So the
`deny_bots`, `auth.required`, `csrf` and `admin.only` laws on those routes fail on the
older references as well. None of these counts as a finding, because a finding has to
hold on the reference. Rust and its reference violated the same 135 laws.

## Rust port: triaged findings

| # | law(s) | root cause | class | severity | UI-reachable | Rails `90b3300` with the same witness | covered by port tests / shared gates? |
|---|---|---|---|---|---|---|---|
| R1 | `deactivated.clean` (fail 1454/2418: the leaked session persists, so every later step fails) | Sign-in checks the password, then inserts the session in a separate write with no recheck. A deactivation that commits in between leaves a working session for a deactivated user. | **real bug, inherited**: Rails `90b3300` has the same race. Upstream fixed it in Rails `017e5fe` (2026-12-10, `Session#user_can_still_sign_in`), after the port's snapshot (`6dae2fd`, 2026-10-09). | privacy/authorization: the deactivated user stays signed in (`GET /` renders their signed-in page) and keeps their direct rooms | yes, on timing: an admin deactivates while the user signs in | **same behaviour**: 9/10 and 2/10 in two runs of 10 trials. Rails `b48ff19`: 0/10 and 0/20 (fixed). Also violated in the lawgen run on Rails `c8f74a0`. | no: no race test for sign-in vs deactivation in the port, and nothing about deactivation in `once-campfire-verification` |
| R2 | `deactivated.leaves_shared_rooms` (fail 2/51) | The member's `POST /rooms/closeds` is authenticated on a reader, then queues behind the deactivation on the single writer. It then grants the now-deactivated creator a membership, because grantees are `existing_user_ids` with no active filter (the same as Rails B4, `User.where(id:)`) and the actor is not re-checked. | **real bug, port-specific in practice**: the root cause is shared with B4, but the port widens the window | data integrity (low): a deactivated user is a member of a closed room, and listed in it. They cannot sign in unless R1 also hits. | yes, on timing: an admin deactivates while the user creates a room | **not reproduced**: 0/90 (runs of 10, 30, 10 and 40 trials; in the 40-trial run, 20 rooms were created and none leaked). Rust: 13/60 (2/10, 1/10, then 10/40, with 28 of 40 rooms created). | no |

Witnesses: `driver/port_repro.py` (scenarios `login_vs_deactivate` and
`closed_room_vs_deactivate`). Each one signs up an admin and N members through
`/first_run` and the join link. For each member it then fires the two requests
together, behind a thread barrier, and reads SQLite afterwards. The Rust build is the
unmodified `cargo build --release -p campfire` binary. The Rails copy is an unmodified
`git archive 90b3300`, plus the Rails adapter's harness-only cache initializer, which
only matters under `LAWGEN_HARNESS=1`. The witness sends real CSRF tokens, so the
header-only patch below is not involved. Transcripts are on rubix2 in
`~/lawgen-campfire/.work/ports/repro-*.txt`.

In the other direction, the Rust port holds laws that its reference violates:
`no_server_error GET /rooms/directs/:id` (B2, a documented difference: it redirects),
`no_server_error GET /searches` (B3) and `no_server_error GET /users/:user_id/profile`
(B5). It reproduces B1 (500 on `DELETE /rooms/opens/:id` and `/rooms/closeds/:id`) and
B4 exactly as Rails does.

Nothing on rich text, media or push surfaced. The driver never exercises those
beyond plain message bodies and fake push keys.

## Spinel: why it did not build

1. `roundhouse --target spinel` from a `git archive` of `~/git/roundhouse` HEAD
   (`5c57cc607`) **refuses `b48ff19`** in strict mode (18 unsupported, 49 type
   errors). It **emits `c8f74a0`** cleanly, which is the revision Roundhouse's CI pins.
   So the reference became Rails `c8f74a0`, which was run.
2. `spin build` with rubix2's Spinel (`~/git/spinel`, `36ab47d8af`, 2026-12-17) failed in
   the compiler. First came `--rbs seed contradicted: ActionText__Fragment
   @pending_removals`. Spinel master fixed that on 2026-12-18 (`574db3d778`, "A row of
   boxed values is no evidence against an Array[Array[Integer]] seed"). I dropped that
   one pin from the emitted tree's `runtime/action_text.rbs` and rebuilt. The second
   build then failed with `internal error: a presence test reads the version cell
   $__spinel_ver_6212, which no reader kept`. Master has version-cell fixes from
   2026-12-17/18 in that area.
3. A source-matched fallback, Roundhouse `38852b7e9` (2026-12-16, rubix2's checkout),
   does not emit `c8f74a0` strictly (11 unsupported, 64 type errors).
4. The published archive `https://roundhouse-rb.dev/campfire/docker.tgz` returns 404.
5. I cloned Spinel master into `.work/ports/spinel-master` but did not build it: the
   permission system denied building it.

What's needed: a Spinel at or after master of 2026-12-18 (or approval to build the
clone). Then `spin build` in `.work/ports/spinel-c8f74a0`, copy `build/bin/blog` to
`campfire` in a run directory with `static/ public/ db/ config/ storage/`, and run
`prun.py --target spinel --seed .work/seed-c8f74a0/campfire.sqlite3` against
`.work/ports/par/rails-c8f74a0`. `adapters/spinel.py` is written but **untested**.

On the compare oracle, from reading only: it compares pages and cable frames
for scripted single-session walks against live Rails. A finding like R1 or R2, a race
between two actors, falls outside it by construction. A 500 on a route the walk visits
(B1–B3 style) would show up as a page difference, but only if Rails at the pinned revision
gives a different status. Where Rails itself 500s, the oracle agrees with it.

## Spinel: built and run (follow-up, 2026-12-19)

**Build.** The build used the same Roundhouse snapshot (`5c57cc607`, emit of `c8f74a0`)
with Spinel `c6894d0f09`. That was Spinel master when Roundhouse `5c57cc607` was
committed (2026-12-18 19:55 UTC), and it contains the `574db3d778` fix. The
`@pending_removals` pin I had removed was restored, so the emitted tree is unmodified.
`spin build` took 35 min and produced a 65 MB binary.

**Spinel master (`8ccb0c6a1c`, 2026-12-19) is not usable for Campfire.** It refuses
its own `packages/net/net/http.rb:1247` ("unsupported proc referencing an uncaptured
outer variable `__pf_blk`"). It does this with both the old and the current Roundhouse
emits.

**Run.** 12 instances, same settings as the reference. 4,312 steps in 4 min 39 s. The
reference Rails `c8f74a0` had 135 violated, 26 not tested and 625 held. Spinel had 154
violated, 32 not tested and 600 held. 21 laws fail on Spinel and hold on Rails;
`compare.py` lists them. They group into these root causes:

| # | cause | laws | witness (Spinel / Rails `c8f74a0`) | class | user-reachable |
|---|---|---|---|---|---|
| S1 | `Array#to_sentence` is missing from the runtime. Every direct-room page, its edit page and the profile page return 500; message rendering logs the error. | `no_server_error` on GET `/rooms/:id`, `/rooms/:room_id/@:message_id`, `/rooms/directs/:id/edit` and others | `direct_view`: 500 on all three / 200 | real, **high**: direct rooms cannot be opened | yes, any direct room |
| S2 | Concurrent creation of the same direct room with 3+ members makes duplicate rooms. Rails finds the existing room; Spinel creates two. | `direct.unique`, `direct.unique.race` | `direct_three_race`: 10/10 / 0/10. Sequential, and 2-person races: not reproduced on either. | real, low–medium: duplicate conversations | yes, double-submit |
| S3 | `User#update_bot!` is missing. Renaming a bot returns 500 and does nothing. | `no_server_error PATCH /account/bots/:id` | `bot_update`: 500 / 302 | real, low (admin only) | yes |
| S4 | `has_secure_token` generates base62 tokens; Rails uses base58, which excludes `0 O I l`. | `inv.sessions.token.secure_token` | every session in the run | real, cosmetic (entropy is fine) | no |
| S5 | The binary reads `./app/assets/images/logos/app-icon.png` at run time, but the deployment list in `docs/guide/spinel.md` (binary, `static/`, `public/`, `db/`, `config/`, `storage/`) omits `app/assets`. | `no_server_error GET /account/logo` | the default logo returns 500 when deployed per the guide | packaging/docs, low | yes |
| S6 | `AbstractController::DoubleRenderError` on message update and delete through the bot routes and method-override POSTs. | `no_server_error` on PATCH/PUT/DELETE `/rooms/:room_id/(bot\|:bot_key)/messages/:id` and `/rooms/:room_id/messages/:id` | seen in the run only; the plain-browser `message_edit` witness does not trigger it | likely real, not witnessed | probably (bots) |
| S7 | Presence counts: tabs are not counted, and a closed connection is not cleared. | `presence.counts_tabs` (71/74), `presence.closed` (14/74) | run only | likely real, not witnessed | yes (cable) |
| S8 | `BCrypt::Errors::InvalidHash` on POST `/session` (2 of 115). | `no_server_error POST /session` | run only | not triaged | ? |
| S9 | Deactivation racing closed-room creation (as R2). | `deactivated.leaves_shared_rooms` (2/56) | run only | likely the R2 pattern | timing |

Not a Spinel finding: `no_server_error GET /rooms` and GET `/searches` with no rooms
appear in the diff, but the `roomless` witness gives 500 on Rails `c8f74a0` too. This is
B3. The reference run simply never reached the roomless state.

Also seen: every instance logs `SQLite WAL checkpoint failed: LocalJumpError: no block
given (yield)`, and `/assets/application.css` returns 404.

**Would the compare oracle see them?** S1 would, if its walk opens a direct room. S3
and S5 would only if the walk covers bot editing or the default logo. S2, S7 and S9
need concurrent actors, so they fall outside a single-session walk.

**Current Roundhouse (`299e9f9`, remote HEAD, 199 commits past `5c57cc607`).** Emitted
CI-style (plain tarball, `--allow-unsupported`), it emits both `c8f74a0` and the fork
`b48ff19`. Emitting from a tree with an installed bundle makes Roundhouse ingest the gem
sources (resque, redis, kredis) and refuse; that is what failed earlier. The `b48ff19`
emit needed two harness patches to compile; the originals are kept beside the tree:

1. `app/models/background_jobs.rb` keeps `require "resque/pool"` even though Roundhouse
   replaced the resque constants with `raise`. The code is dead, so I commented out the
   line.
2. `app/controllers/users_controller.rb#user_params` returns `UserParams` in its `else`
   branch, contradicting its own `UsersUserParams` signature. Spinel refuses this
   ("seed contradicted"). I made that branch build a `UsersUserParams` the way the
   other type reads `email_address`.

Results with current Roundhouse:

* `b48ff19`: with Spinel `c6894d0f09`, still 9 refusals, almost all in the Slack and
  Discord import feature (`establish_connection`, `no_touching`, `helpers`,
  `render`, `from_attachable`). Not built.
* `c8f74a0`: builds with Spinel `c6894d0f09`. The law run fails the same causes, S1
  to S9: 20 laws fail on Spinel and hold on Rails. The one exception is the logo,
  because that run directory included `app/assets/images`. Nothing above is fixed in
  `299e9f9`.

**Roundhouse CI's own combination.** Full validation has failed
`campfire-spinel-build` since 2026-12-19 06:22 UTC. With Spinel `23438354df` it hits
the same `net/http.rb:1247` refusal. The last run that built the binary (run
50436776129) used Roundhouse `06b68fa92` and Spinel `793f9ca740`. Its advisory
`campfire-spinel-compare` failed with `GET /rooms/1: got 500, want 200`, which is
consistent with S1.

## Harness changes made for these runs

* `driver/prun.py`: `--target`, `--pristine`, `--slots`, `--seed` (defaults unchanged).
* `driver/lawdriver.py`: the state reader fits each table query to the schema present.
  A missing table reads as empty and a missing column as NULL, because the upstream
  revisions lack the `b48ff19` tables (custom emoji, imports and others). On `b48ff19`
  every query is unchanged.
* `adapters/rust.py`: drives the port's app listener (`TARGET_PORT`), with the front
  server on a throwaway port. Storage goes in the slot, and there is no Redis, so
  settle falls back on DB reads. Second instance: `CAMPFIRE_RESPONSE_CACHE_MB=0`.
* `adapters/rails_upstream.py`: for upstream revisions that run jobs in `resque-pool`
  (Procfile) rather than in Puma. It starts a one-worker pool on the run's Redis.
  Without it, every write waited out the 30 s job settle. Revisions before header-only
  CSRF (such as `90b3300`) also get a harness-only initializer that backports Rails'
  `verified_via_header_only?` in place of the token check. The driver sends
  Sec-Fetch-Site and never scrapes tokens, and the port itself uses Sec-Fetch-Site (its
  README). This touches only the reference used for the law runs, not the witnesses.
* `driver/compare.py`, `driver/port_repro.py`: new.
* Seeds: `bin/rails db:prepare` of each reference revision (`.work/seed-90b3300`,
  `.work/seed-c8f74a0`). The Rust port runs on Rails' schema as is.

## Bottom line

On the Rust port, a short run gave two findings. One is a real port-specific bug of
low severity (R2). The other, after triage, is an upstream Rails race the port
inherited (R1). Upstream has fixed R1 since, and lawgen also caught it on Rails
`c8f74a0`. Nothing else differed from the reference.

On Spinel, the first short run gave 21 law findings, which group into 9 root causes.
Four are witnessed against an unmodified binary and do not occur on Rails: S1, the
missing `to_sentence` that makes direct rooms unopenable; S2, duplicate direct rooms;
S3, bot rename; and S5, the packaging gap. S4 is a cosmetic token-format difference.
The rest are seen in the run but not yet witnessed.
