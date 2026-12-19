# lawgen

> **Work in progress.** lawgen is a research prototype. The interfaces change from one
> round to the next, the setup assumes a Unix machine with the toolchains below, and
> the bug findings in this README and in [`FINDINGS-PORTS.md`](FINDINGS-PORTS.md) are
> **preliminary**. Each has a witness: a minimal request sequence, run against an
> unmodified build and checked against the reference Rails. None has yet been
> confirmed by the maintainers of the projects concerned.

lawgen derives executable laws from a Rails app's declarations: schema, models,
associations, routes and filters. It then checks those laws against any running
implementation of the app. A driver sends the requests a browser would and reads the
SQLite database after every step. The laws are Lean predicates over that state.

The worked example is [Campfire](https://github.com/basecamp/once-campfire). The
example covers the Rails implementation at `b48ff19`, the
[Rust port](https://github.com/basecamp/once-campfire-rust), and
[Roundhouse](https://github.com/roundhouse-rb/roundhouse)'s Spinel build. An earlier
round, lawgen v1, ran the Rails blog app on Roundhouse's targets. This repository is
v2, generalised from that.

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

## Setup

lawgen needs these tools:

* Python 3.12+ and [uv](https://docs.astral.sh/uv/). `check.sh` creates
  `.work/venv` with `hypothesis requests websocket-client`.
* Lean 4 via [elan](https://github.com/leanprover/elan). The version is pinned in
  `lean-toolchain`.
* Rust via rustup, for `export/`.
* A clone of [Roundhouse](https://github.com/roundhouse-rb/roundhouse). Set
  `ROUNDHOUSE=/path/to/roundhouse`. `check.sh` copies its `HEAD` into
  `.work/rh-src` (with `git archive`) and builds `export/` against that copy. Only
  Roundhouse's *ingest* is used: it reads the app and does not compile it.
* Whatever the target app needs to run. For Campfire on Rails, that is Ruby, Bundler,
  Redis and SQLite.

`.work/` holds every build, clone, seed and result. It is gitignored.

## Pointing lawgen at a new app

The pipeline has five parts:

1. **declarations:** `export/` prints the app's declarations;
2. **generated laws:** `gen/lawgen.py` generates laws from them;
3. **hand-written laws:** for rules that live in code and comments, not in
   declarations;
4. **a driver:** exercises the app;
5. **the evaluator:** `lawcheck` judges the recorded steps.

Here is what is generic and what was written for Campfire:

| part | generic | written for Campfire |
|---|---|---|
| `export/`, `gen/lawgen.py` | yes, for any Rails app Roundhouse can ingest | a few law families target Rails conventions Campfire uses (`protect_from_forgery using: :header_only`, `Current.user` scoping) |
| `lean/Lawgen/Core.lean`, `lawcheck` | yes | — |
| `lean/Lawgen/Hand.lean` | — | all 30 laws |
| `driver/lawdriver.py`, `run.py`, `prun.py` | yes: state reader, SMTP sink, concurrent steps, parallel runner | — |
| `driver/campfire.py` | — | sign-up and sign-in, the route sweep's parameters, the tour, the random-phase actions |
| `adapters/*.py` | the shape: start, stop, reset the DB, base URL | each adapter |

To point lawgen at a new app:

1. Run `export/` and `gen/lawgen.py` on the app. Read the generated law list, and
   expect some families not to apply.
2. Write `adapters/<app>.py` by copying `adapters/rails.py`.
3. Write `driver/<app>.py`, using `campfire.py` as the template. Most of the work is
   here: how users sign up and sign in, valid parameters for each route, and which
   actions the random phase may take.
4. Write a handful of hand-written laws for the rules that matter most and that
   declarations don't express.
5. Run with a small budget. Triage every violation as a real bug, a law that claims
   too much, or a driver problem before trusting the counts. Then run a seeded mutant
   or two to confirm the laws can fail.

The SQLite state reader assumes one database file. Another database needs a
different reader.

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

Summary: laws catch 25 of 29 and Campfire's tests catch 24 of 29 (both 21, laws only 4,
tests only 3, neither 1, not viable 0). "(replay)" marks a catch made while replaying the
clean run, before the fresh search. Two mutants, `direct-no-transaction` and
`presence-no-lock`, first scored as law catches through 599s (the fd leak). Rescored
after the fix, they are tests-only.

The misses:
* `search-unscoped` is tests-only: the search results are drawn from every room, and
  no driven search hit another room's message.
* `csrf-off` is caught by neither. Removing Campfire's own `protect_from_forgery` line
  leaves Rails' default forgery protection on, so cross-site writes are still refused.
  Probably equivalent.

| mutant | outcome | laws beyond baseline | Campfire tests failing (beyond baseline) | law time |
|---|---|---|---|---|
| admin-only-off | both | `admin.only PATCH /account/bots/:id` (replay) | 8: `Accounts::CustomStylesControllerTest#test_non-admins_cannot_update`, `Accounts::Imports::RetriesControllerTest#test_only_administrators_can_try_again` … | 40.6 s |
| ban-keeps-sessions | both | `banned.no_sessions` (replay) | 3: `User::BannableTest#test_banning_someone_who_only_signed_in_from_private_addresses_bans_them_without_banning_an_address`, `Users::BansControllerTest#test_create_bans_user_who_has_sessions_from_private_addresses` … | 66.0 s |
| banned-ip-allowed | both | `banned_ip.refused` (replay) | 1: `BlockBannedRequestsTest#test_POST_requests_from_banned_IPs_are_blocked_with_429` | 62.1 s |
| boosts-unscoped | laws-only | `scoped.current_user GET /messages/:message_id/boosts` (replay) | 0 | 65.6 s |
| cache-key-no-user | laws-only | `cache.no_cross_user` (replay) | 0 | 65.8 s |
| can-administer-anyone | both | `admin.or_creator DELETE /rooms/:room_id/messages/:id`, `message.edit_delete.authorized` (replay) | 4: `Messages::ByBotsControllerTest#test_destroy_can't_touch_a_message_the_bot_did_not_create`, `Messages::ByBotsControllerTest#test_update_can't_touch_a_message_the_bot_did_not_create` … | 63.5 s |
| can-administer-ignores-creator | both | `message.edit.creator_allowed` (replay) | 8: `Accounts::CustomEmojisControllerTest#test_index_lists_every_emoji_by_name,_with_a_remove_button_only_on_the_ones_you_can_remove`, `Accounts::CustomEmojisControllerTest#test_people_remove_their_own_emoji,_and_admins_remove_any` … | 88.6 s |
| csrf-off | neither | — | 0 | 140.0 s |
| csrf-skipped-messages | laws-only | `csrf DELETE /rooms/:room_id/bot/messages/:id`, `csrf POST /rooms/:room_id/messages` (replay) | 0 | 40.7 s |
| deactivate-keeps-memberships | both | `deactivated.leaves_shared_rooms` (replay) | 1: `UserTest#test_deactivating_a_user_deletes_push_subscriptions,_searches,_memberships_for_non-direct_rooms,_and_changes_their_email_address` | 64.9 s |
| deactivate-keeps-sessions | both | `deactivated.clean` (replay) | 1: `UserTest#test_deactivating_a_user_deletes_their_sessions` | 67.2 s |
| deny-bots-off | both | `deny_bots DELETE /account/custom_emojis/:id`, `deny_bots GET /`, `deny_bots POST /users/:user_id/push_subscriptions/:push_subscription_id/test_notifications`, `deny_bots PUT /rooms/:room_id/messages/:id` (replay) | 1: `Messages::ByBotsControllerTest#test_regular_messages_index_remains_denied_for_bots` | 40.8 s |
| direct-no-transaction | tests-only | — | 1: `Rooms::DirectConcurrencyTest#test_two_requests_at_once_for_the_same_pair_get_the_same_room` | 143.9 s |
| index-not-removed | both | `search_index.matches_messages` (replay) | 1: `RoomTest#test_destroying_one_message_at_a_time_leaves_nothing_of_the_room_behind` | 67.1 s |
| join-no-open-rooms | both | `open_rooms.complete` (replay) | 3: `UserTest#test_creating_users_grants_membership_to_the_open_rooms`, `UserTest#test_memberships_granted_to_the_open_rooms_are_like_any_other` … | 36.0 s |
| open-room-no-grant | both | `open_rooms.complete`, `open_rooms.complete.after_unban` (replay) | 4: `Rooms::OpenTest#test_grants_access_to_all_users_after_becoming_open`, `Rooms::OpenTest#test_grants_access_to_all_users_after_creation` … | 90.1 s |
| password-change-keeps-sessions | both | `password.change_ends_sessions` (replay) | 8: `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page`, `ResetPasswordScriptTest#test_resets_a_password_without_the_current_one_and_signs_out_every_session` … | 65.0 s |
| presence-no-lock | tests-only | — | 1: `MembershipTest#test_connections_that_open_together_each_count` | 143.6 s |
| record-cache-no-epoch | both | `auth.required GET /account/edit` (replay) | 4: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page` … | 67.2 s |
| reset-check-outside-transaction | both | `reset_token.once.race` (replay) | 1: `UserPasswordResetTest#test_two_resets_with_the_same_token_at_the_same_time_can't_both_win` | 64.4 s |
| response-cache-never-cleared | both | `auth.required GET /account/edit`, `auth.required GET /users/:user_id/sidebar` (replay) | 11: `CachedResponsesTest#test_a_cached_message_shows_a_custom_emoji_added_after_it_was_cached`, `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields` … | 72.1 s |
| room-creation-unrestricted | both | `room.create.restricted` (replay) | 2: `Rooms::ClosedsControllerTest#test_create_forbidden_by_non-admin_when_account_restricts_creation_to_admins`, `Rooms::OpensControllerTest#test_create_forbidden_by_non-admin_when_account_restricts_creation_to_admins` | 61.3 s |
| room-destroy-anyone | both | `admin.or_creator DELETE /rooms/:id`, `room.update_destroy.authorized` (replay) | 3: `Rooms::ClosedsControllerTest#test_only_admins_or_creators_can_update`, `Rooms::OpensControllerTest#test_only_admins_or_creators_can_update` … | 44.2 s |
| room-scope-all-rooms | both | `cache.no_cross_user`, `privacy.messages`, `scoped.current_user GET /rooms/:id` (replay) | 2: `CachedResponsesTest#test_cached_room_access_and_sessions_are_checked_afresh`, `Rooms::ClosedsControllerTest#test_remove_yourself` | 68.1 s |
| roomscoped-any-member | both | `cache.no_cross_user`, `privacy.messages` (replay) | 5: `Rooms::InvolvementsControllerTest#test_a_non-admin_can_update_their_room_involvement`, `Rooms::InvolvementsControllerTest#test_update_involvement_sends_turbo_update_when_becoming_visible_and_when_going_invisible` … | 65.3 s |
| search-unscoped | tests-only | — | 1: `Message::SearchableTest#test_bounded_search_keeps_older_reachable_hits_behind_inaccessible_matches` | 135.2 s |
| unread-marks-invisible | laws-only | `unread.invisible` (replay) | 0 | 70.3 s |
| unread-marks-poster | both | `unread.not_poster` (replay) | 1: `RoomTest#test_a_new_message_marks_unread_the_members_who_had_read_the_room_and_leaves_the_unread_ones_as_they_were` | 44.0 s |
| unread-overwrites | both | `unread.keeps_earlier` (replay) | 1: `RoomTest#test_a_new_message_marks_unread_the_members_who_had_read_the_room_and_leaves_the_unread_ones_as_they_were` | 44.3 s |

Outcomes: both 21, laws-only 4, neither 1, tests-only 3

| law family | mutants caught |
|---|---|
| `cache.no_cross_user` | 3 |
| `scoped.current_user` | 2 |
| `admin.or_creator` | 2 |
| `open_rooms.complete` | 2 |
| `auth.required` | 2 |
| `privacy.messages` | 2 |
| `admin.only` | 1 |
| `banned.no_sessions` | 1 |
| `banned_ip.refused` | 1 |
| `message.edit_delete.authorized` | 1 |
| `message.edit.creator_allowed` | 1 |
| `csrf` | 1 |
| `deactivated.leaves_shared_rooms` | 1 |
| `deactivated.clean` | 1 |
| `deny_bots` | 1 |
| `search_index.matches_messages` | 1 |
| `open_rooms.complete.after_unban` | 1 |
| `password.change_ends_sessions` | 1 |
| `reset_token.once.race` | 1 |
| `room.create.restricted` | 1 |
| `room.update_destroy.authorized` | 1 |
| `unread.invisible` | 1 |
| `unread.not_poster` | 1 |
| `unread.keeps_earlier` | 1 |

| test file | mutants caught |
|---|---|
| `test/models/user_test.rb` | 4 |
| `test/controllers/cached_responses_test.rb` | 4 |
| `test/controllers/messages/by_bots_controller_test.rb` | 3 |
| `test/models/room_test.rb` | 3 |
| `test/controllers/rooms/opens_controller_test.rb` | 3 |
| `test/controllers/rooms/closeds_controller_test.rb` | 3 |
| `test/controllers/users/bans_controller_test.rb` | 2 |
| `test/controllers/rooms_controller_test.rb` | 2 |
| `test/models/record_cache_test.rb` | 2 |
| `test/controllers/accounts_controller_test.rb` | 1 |
| `test/controllers/accounts/imports/retries_controller_test.rb` | 1 |
| `test/controllers/accounts/join_codes_controller_test.rb` | 1 |
| `test/controllers/accounts/custom_styles_controller_test.rb` | 1 |
| `test/controllers/accounts/imports_controller_test.rb` | 1 |
| `test/controllers/accounts/users_controller_test.rb` | 1 |
| `test/models/user/bannable_test.rb` | 1 |
| `test/controllers/concerns/block_banned_requests_test.rb` | 1 |
| `test/controllers/messages_controller_test.rb` | 1 |
| `test/controllers/accounts/custom_emojis_controller_test.rb` | 1 |
| `test/models/rooms/direct_concurrency_test.rb` | 1 |
| `test/controllers/users_controller_test.rb` | 1 |
| `test/models/rooms/open_test.rb` | 1 |
| `test/controllers/users/profiles_controller_test.rb` | 1 |
| `test/script/admin/reset_password_test.rb` | 1 |
| `test/controllers/sessions/password_resets_controller_test.rb` | 1 |
| `test/models/membership_test.rb` | 1 |
| `test/models/user_password_reset_test.rb` | 1 |
| `test/models/response_cache_test.rb` | 1 |
| `test/controllers/fragment_cache_test.rb` | 1 |
| `test/controllers/rooms/involvements_controller_test.rb` | 1 |
| `test/controllers/rooms/refreshes_controller_test.rb` | 1 |
| `test/models/message/searchable_test.rb` | 1 |

### Mechanical (150, unbiased sample)

`mutants/mech.py` adapts `caracal/bench/ruby_mutants.py`: same 15 operators, same
rules for code versus strings/comments. It found 416 candidate single-operator
mutants in `app/**/*.rb`, excluding `app/models/import/**`. A uniform random sample of
150 (seed 1) gave 92 in models, 29 in controllers, 25 in helpers and 4 in channels.

Summary: laws catch 14 of 150 and tests catch 80 of 150 (both 11, laws only 3, tests
only 69, neither 67, not viable 0). No mutant failed to boot. The four that broke
`first_run` or sign-in are counted as viable, since not every test failed. Many of
the 67 "neither" look equivalent or unobservable over HTTP + SQLite, for example 12
image dimensions in `app/models/sound.rb`, image variant sizes, `playable_video`, and
opengraph fetching (no outbound HTTP is driven). The laws-only catches are:
* `rooms_controller.rb:24` (`||`→`&&` in the RecordCache key), caught by
  `scoped.current_user.type GET /rooms/opens/:id/edit`;
* `rooms_controller.rb:53` (`&&`→`||`), a 500 on `GET /rooms/:room_id/@:message_id`;
* `boost.rb:2` (`touch: true`→`false`), caught by `boosts.message.touch`.

Two mechanical mutants first had 599 artifacts and were rescored.
`accounts/users_controller.rb:24` lost its law catch.

| mutant | outcome | laws beyond baseline | Campfire tests failing (beyond baseline) | law time |
|---|---|---|---|---|
| `app/channels/room_messages_channel.rb:23:34:const-inc` | neither | — | 0 | 153.4 s |
| `app/channels/room_messages_channel.rb:23:44:eq-ne` | tests-only | — | 2: `RoomMessagesViaStockTurboChannelTest#test_the_stock_turbo_channel_refuses_to_serve_a_room_message_stream`, `RoomMessagesViaStockTurboChannelTest#test_the_stock_turbo_channel_still_serves_the_room_list_stream` | 153.6 s |
| `app/channels/room_messages_channel.rb:27:54:const-inc` | neither | — | 0 | 154.7 s |
| `app/channels/room_messages_channel.rb:29:33:and-or` | tests-only | — | 4: `RoomMessagesChannelTest#test_a_member_may_subscribe_to_a_room's_message_stream`, `RoomMessagesChannelTest#test_a_revoked_member_may_not_re-subscribe_with_a_stream_name_harvested_while_a_member` … | 155.1 s |
| `app/controllers/accounts/custom_styles_controller.rb:7:36:true-false` | neither | — | 0 | 151.7 s |
| `app/controllers/accounts/users_controller.rb:24:83:or-and` | tests-only | — | 1: `Accounts::UsersControllerTest#test_update` | 133.7 s |
| `app/controllers/autocompletable/custom_emojis_controller.rb:3:74:const-inc` | tests-only | — | 1: `Autocompletable::CustomEmojisControllerTest#test_index_lists_at_most_20_emoji` | 150.7 s |
| `app/controllers/autocompletable/custom_emojis_controller.rb:4:19:false-true` | neither | — | 0 | 151.7 s |
| `app/controllers/autocompletable/users_controller.rb:23:31:or-and` | tests-only | — | 3: `Autocompletable::UsersControllerTest#test_search_matches_names_regardless_of_case_beyond_ASCII`, `Autocompletable::UsersControllerTest#test_search_results_escape_HTML_in_names` … | 154.0 s |
| `app/controllers/autocompletable/users_controller.rb:3:105:const-inc` | neither | — | 0 | 151.5 s |
| `app/controllers/autocompletable/users_controller.rb:6:35:false-true` | neither | — | 0 | 151.4 s |
| `app/controllers/concerns/allow_browser.rb:4:63:const-inc` | neither | — | 0 | 150.7 s |
| `app/controllers/concerns/authentication.rb:100:54:or-and` | both | `no_server_error POST /session` (replay) | 291: `Accounts::Bots::KeysControllerTest#test_update`, `Accounts::BotsControllerTest#test_create` … | 45.0 s |
| `app/controllers/concerns/cached_responses.rb:110:35:and-or` | both | `no_server_error GET /rooms/:room_id/bot/messages` (replay) | 8: `CachedResponsesTest#test_cache_can_be_disabled`, `ContentSecurityPolicyTest#test_scripts_may_load_from_a_configured_asset_host,_however_it's_written` … | 64.2 s |
| `app/controllers/concerns/cached_responses.rb:110:8:drop-not` | tests-only | — | 6: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation` … | 147.9 s |
| `app/controllers/concerns/cached_responses.rb:113:8:drop-not` | tests-only | — | 12: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation` … | 149.7 s |
| `app/controllers/concerns/cached_responses.rb:13:66:and-or` | neither | — | 0 | 148.5 s |
| `app/controllers/concerns/cached_responses.rb:91:25:eq-ne` | tests-only | — | 6: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation` … | 149.0 s |
| `app/controllers/concerns/cached_responses.rb:91:28:const-inc` | tests-only | — | 6: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation` … | 148.3 s |
| `app/controllers/concerns/cached_responses.rb:91:70:and-or` | neither | — | 0 | 152.0 s |
| `app/controllers/concerns/cached_responses.rb:91:89:eq-ne` | tests-only | — | 6: `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields`, `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation` … | 154.6 s |
| `app/controllers/concerns/cached_responses.rb:93:24:eq-ne` | both | `no_server_error GET /rooms/:id`, `no_server_error GET /rooms/:room_id/messages`, `no_server_error GET /users/:user_id/sidebar` (replay) | 6: `CachedResponsesTest#test_a_cached_message_shows_a_custom_emoji_added_after_it_was_cached`, `CachedResponsesTest#test_a_commit_after_authentication_cannot_admit_captured_user_fields` … | 63.2 s |
| `app/controllers/concerns/cached_responses.rb:99:66:eq-ne` | both | `cache.transparent` (replay) | 2: `CachedResponsesTest#test_a_compressed_page_answers_a_browser's_revalidation`, `CachedResponsesTest#test_gzip_bytes_are_reused_and_identity_negotiation_stays_separate` | 72.0 s |
| `app/controllers/concerns/inline_script_hashes.rb:34:20:eq-ne` | both | `no_server_error POST /first_run` | 386: `Accounts::Bots::KeysControllerTest#test_update`, `Accounts::BotsControllerTest#test_create` … | 12.9 s |
| `app/controllers/rooms_controller.rb:24:92:or-and` | laws-only | `scoped.current_user.type GET /rooms/opens/:id/edit` (replay) | 0 | 66.5 s |
| `app/controllers/rooms_controller.rb:45:79:drop-not` | both | `room.create.restricted` (replay) | 2: `Rooms::ClosedsControllerTest#test_create_forbidden_by_non-admin_when_account_restricts_creation_to_admins`, `Rooms::OpensControllerTest#test_create_forbidden_by_non-admin_when_account_restricts_creation_to_admins` | 67.0 s |
| `app/controllers/rooms_controller.rb:53:38:and-or` | laws-only | `no_server_error GET /rooms/:room_id/@:message_id` (replay) | 0 | 68.5 s |
| `app/controllers/sessions_controller.rb:3:17:const-inc` | neither | — | 0 | 151.1 s |
| `app/controllers/sessions/password_resets_controller.rb:5:17:const-inc` | neither | — | 0 | 145.8 s |
| `app/controllers/users/email_address_changes_controller.rb:18:37:ne-eq` | both | `no_server_error GET /users/:user_id/email_address_changes/:token` (replay) | 6: `Users::EmailAddressChangesControllerTest#test_a_link_for_someone_else_changes_nothing`, `Users::EmailAddressChangesControllerTest#test_a_link_stops_working_once_the_email_address_changes_some_other_way` … | 70.7 s |
| `app/controllers/users/email_verifications_controller.rb:27:51:ne-eq` | tests-only | — | 8: `Users::EmailVerificationsControllerTest#test_create_emails_a_link_to_finish_signing_up`, `Users::EmailVerificationsControllerTest#test_create_sends_nothing_to_anything_but_one_email_address` … | 150.2 s |
| `app/controllers/users/profiles_controller.rb:55:6:drop-not` | tests-only | — | 2: `Users::ProfilesControllerTest#test_any_current_password_sent_counts_toward_the_rate_limit,_however_blank_it_looks`, `Users::ProfilesControllerTest#test_attempts_to_change_the_password_are_rate_limited_like_signing_in` | 152.4 s |
| `app/controllers/users/sidebars_controller.rb:16:123:const-inc` | neither | — | 0 | 152.6 s |
| `app/helpers/application_helper.rb:27:42:or-and` | neither | — | 0 | 155.8 s |
| `app/helpers/application_helper.rb:3:26:or-and` | neither | — | 0 | 146.9 s |
| `app/helpers/broadcasts_helper.rb:10:40:true-false` | neither | — | 0 | 146.3 s |
| `app/helpers/color_scheme_helper.rb:15:23:eq-ne` | neither | — | 0 | 140.9 s |
| `app/helpers/content_filters/remove_solo_unfurled_link_text.rb:34:60:or-and` | tests-only | — | 2: `ContentFiltersTest#test_entire_message_contains_an_unfurled_URL_from_x.com_but_unfurls_to_twitter.com`, `ContentFiltersTest#test_entire_message_contains_an_unfurled_URL_from_x.com_with_query_params` | 140.7 s |
| `app/helpers/content_filters/remove_solo_unfurled_link_text.rb:42:19:and-or` | neither | — | 0 | 140.6 s |
| `app/helpers/content_filters/remove_solo_unfurled_link_text.rb:7:31:eq-ne` | tests-only | — | 5: `ContentFiltersTest#test_entire_message_contains_an_unfurled_URL`, `ContentFiltersTest#test_entire_message_contains_an_unfurled_URL_from_x.com_but_unfurls_to_twitter.com` … | 140.6 s |
| `app/helpers/content_filters/sanitize_attributes.rb:38:34:plus-minus` | tests-only | — | 3: `ContentFiltersTest#test_SanitizeAttributes_neutralizes_unsafe_input_and_preserves_benign_content_on_its_isolated_sanitizer`, `ContentFiltersTest#test_message_with_a_table_keeps_the_table` … | 140.6 s |
| `app/helpers/content_filters/sanitize_attributes.rb:3:4:true-false` | tests-only | — | 4: `ContentFiltersTest#test_SanitizeAttributes_neutralizes_unsafe_input_and_preserves_benign_content_on_its_isolated_sanitizer`, `ContentFiltersTest#test_message_with_a_data_URI_link` … | 141.5 s |
| `app/helpers/custom_emojis_helper.rb:26:41:true-false` | neither | — | 0 | 140.4 s |
| `app/helpers/messages/attachment_presentation.rb:10:44:or-and` | tests-only | — | 7: `Message::PlayableVideoTest#test_an_HEVC_video_gets_an_H.264_copy_in_a_job,_which_the_room_switches_to,_and_keeps_its_original`, `MessagesCachingTest#test_a_page_of_messages_loads_whether_their_previews_were_made_along_with_the_messages,_not_one_at_a_time` … | 140.3 s |
| `app/helpers/messages/attachment_presentation.rb:127:80:true-false` | neither | — | 0 | 140.1 s |
| `app/helpers/messages/attachment_presentation.rb:87:49:and-or` | neither | — | 0 | 141.0 s |
| `app/helpers/messages/attachment_presentation.rb:87:59:le-lt` | neither | — | 0 | 140.6 s |
| `app/helpers/messages_helper.rb:102:36:and-or` | tests-only | — | 1: `FragmentRenderingTest#test_detached_broadcasts_bypass_fragments_without_a_pre-render_model_snapshot` | 140.4 s |
| `app/helpers/messages_helper.rb:102:39:drop-not` | tests-only | — | 1: `MessagesHelperTest#test_plain_text_presentation_is_reused_by_content_rather_than_database_epoch` | 137.5 s |
| `app/helpers/messages_helper.rb:11:65:true-false` | neither | — | 0 | 138.2 s |
| `app/helpers/messages_helper.rb:84:67:or-and` | neither | — | 0 | 137.1 s |
| `app/helpers/rich_text_helper.rb:16:28:true-false` | neither | — | 0 | 138.3 s |
| `app/helpers/rooms_helper.rb:38:66:const-inc` | neither | — | 0 | 137.0 s |
| `app/helpers/rooms_helper.rb:45:61:const-inc` | neither | — | 0 | 138.0 s |
| `app/helpers/rooms/involvements_helper.rb:33:77:plus-minus` | neither | — | 0 | 138.0 s |
| `app/helpers/rooms/involvements_helper.rb:33:82:or-and` | neither | — | 0 | 137.2 s |
| `app/helpers/translations_helper.rb:49:44:const-inc` | neither | — | 0 | 137.7 s |
| `app/helpers/users/profiles_helper.rb:12:61:const-inc` | neither | — | 0 | 136.5 s |
| `app/models/account.rb:11:112:false-true` | tests-only | — | 6: `AccountTest#test_settings`, `Accounts::CustomEmojisControllerTest#test_a_name_taken_by_someone_adding_the_same_emoji_at_the_same_moment_says_why` … | 141.7 s |
| `app/models/account.rb:12:28:false-true` | tests-only | — | 7: `AccountTest#test_email_addresses_are_verified_only_when_turned_on_and_email_is_on`, `AccountTest#test_settings` … | 27.7 s |
| `app/models/account.rb:15:24:or-and` | tests-only | — | 6: `Accounts::CustomEmojisControllerTest#test_a_name_taken_by_someone_adding_the_same_emoji_at_the_same_moment_says_why`, `Accounts::CustomEmojisControllerTest#test_an_emoji_that_can't_be_saved_answers_a_form_submission_with_just_the_errors,_so_the_picked_image_stays` … | 138.3 s |
| `app/models/account.rb:5:50:const-inc` | neither | — | 0 | 139.6 s |
| `app/models/account.rb:6:50:const-inc` | neither | — | 0 | 139.4 s |
| `app/models/account.rb:9:32:true-false` | tests-only | — | 2: `AccountTest#test_a_logo_with_more_pixels_than_the_limit_is_rejected`, `AccountsControllerTest#test_a_logo_with_more_pixels_than_the_limit_isn't_saved` | 139.2 s |
| `app/models/account/joinable.rb:14:44:const-inc` | tests-only | — | 1: `Account::JoinableTest#test_new_accounts_get_a_joinable_code` | 137.4 s |
| `app/models/application_platform.rb:34:35:and-or` | neither | — | 0 | 138.5 s |
| `app/models/application_platform.rb:42:4:drop-not` | tests-only | — | 1: `RoomsControllerTest#test_show_renders_notification_help_for_each_platform` | 137.4 s |
| `app/models/boost.rb:2:30:true-false` | laws-only | `boosts.message.touch` (replay) | 0 | 89.1 s |
| `app/models/current.rb:4:51:true-false` | both | `no_server_error POST /first_run` | 429: `Accounts::Bots::KeysControllerTest#test_update`, `Accounts::BotsControllerTest#test_create` … | 10.8 s |
| `app/models/custom_emoji.rb:12:50:const-inc` | neither | — | 0 | 135.5 s |
| `app/models/custom_emoji.rb:12:55:const-inc` | neither | — | 0 | 137.9 s |
| `app/models/custom_emoji.rb:17:29:true-false` | neither | — | 0 | 136.9 s |
| `app/models/custom_emoji.rb:63:9:drop-not` | tests-only | — | 15: `Accounts::CustomEmojisControllerTest#test_a_name_taken_by_someone_adding_the_same_emoji_at_the_same_moment_says_why`, `Accounts::CustomEmojisControllerTest#test_anyone_can_add_an_emoji` … | 139.9 s |
| `app/models/import.rb:10:31:true-false` | neither | — | 0 | 137.7 s |
| `app/models/import.rb:43:31:and-or` | neither | — | 0 | 138.1 s |
| `app/models/import.rb:70:18:lt-le` | neither | — | 0 | 136.0 s |
| `app/models/import.rb:82:69:const-inc` | tests-only | — | 2: `Import::DiscordTest#test_imports_channels_exported_with_DiscordChatExporter`, `Import::SlackTest#test_imports_people,_rooms_and_messages_from_a_Slack_export` | 138.4 s |
| `app/models/membership/connectable.rb:22:34:ge-gt` | neither | — | 0 | 137.3 s |
| `app/models/membership/connectable.rb:29:72:const-inc` | both | `presence.closed`, `presence.counts_tabs` (replay) | 5: `MembershipTest#test_connections_that_close_together_leave_the_member_disconnected`, `MembershipTest#test_connections_that_open_together_each_count` … | 62.0 s |
| `app/models/membership/connectable.rb:40:47:lt-le` | tests-only | — | 1: `MembershipTest#test_disconnecting` | 135.5 s |
| `app/models/membership/connectable.rb:56:49:true-false` | neither | — | 0 | 136.0 s |
| `app/models/membership/connectable.rb:56:78:const-inc` | tests-only | — | 1: `MembershipTest#test_disconnecting_resets_stale_connection_count` | 135.6 s |
| `app/models/message.rb:36:48:or-and` | tests-only | — | 7: `Message::AttachmentTest#test_creating_a_blank_message_with_attachment_will_use_filename_as_plain_text_body`, `Message::CreationTest#test_an_attachment-only_message_is_attached_before_its_filename_is_indexed` … | 137.0 s |
| `app/models/message/attachment.rb:23:32:or-and` | tests-only | — | 42: `ActiveStorageProcessedRepresentationsTest#test_a_message's_thumbnail_is_served`, `Import::DiscordTest#test_imports_channels_exported_with_DiscordChatExporter` … | 137.2 s |
| `app/models/message/attachment.rb:23:45:le-lt` | tests-only | — | 1: `Message::AttachmentTest#test_an_attachment_over_the_size_limit_is_refused,_and_one_at_it_is_kept` | 138.3 s |
| `app/models/message/pagination.rb:19:6:true-false` | both | `no_server_error GET /rooms/:room_id/refresh` (replay) | 71: `BlockBannedRequestsTest#test_GET_requests_from_banned_IPs_are_allowed`, `CachedResponsesTest#test_a_cached_message_shows_a_custom_emoji_added_after_it_was_cached` … | 46.2 s |
| `app/models/message/pagination.rb:52:36:plus-minus` | neither | — | 0 | 139.2 s |
| `app/models/message/pagination.rb:52:50:plus-minus` | neither | — | 0 | 139.9 s |
| `app/models/message/playable_video.rb:103:35:or-and` | tests-only | — | 3: `Message::PlayableVideoTest#test_H.264_in_another_container_is_copied_into_an_MP4_as_it_is`, `Message::PlayableVideoTest#test_a_message_deleted_while_its_copy_is_made_gets_no_copy,_and_the_copy_is_removed` … | 140.3 s |
| `app/models/message/playable_video.rb:107:36:or-and` | tests-only | — | 5: `Message::PlayableVideoTest#test_H.264_in_another_container_is_copied_into_an_MP4_as_it_is`, `Message::PlayableVideoTest#test_a_message_deleted_while_its_copy_is_made_gets_no_copy,_and_the_copy_is_removed` … | 140.0 s |
| `app/models/message/playable_video.rb:56:37:eq-ne` | tests-only | — | 3: `Message::PlayableVideoTest#test_H.264_in_another_container_is_copied_into_an_MP4_as_it_is`, `Message::PlayableVideoTest#test_an_H.264_MP4_plays_as_it_is` … | 138.8 s |
| `app/models/message/playable_video.rb:60:24:and-or` | tests-only | — | 1: `Message::PlayableVideoTest#test_H.264_in_another_container_is_copied_into_an_MP4_as_it_is` | 138.6 s |
| `app/models/message/playable_video.rb:60:51:eq-ne` | tests-only | — | 2: `Message::PlayableVideoTest#test_H.264_in_another_container_is_copied_into_an_MP4_as_it_is`, `Message::PlayableVideoTest#test_an_H.264_MP4_plays_as_it_is` | 138.9 s |
| `app/models/message/playable_video.rb:69:56:const-inc` | neither | — | 0 | 139.5 s |
| `app/models/message/playable_video.rb:97:39:true-false` | neither | — | 0 | 139.0 s |
| `app/models/message/searchable.rb:27:61:const-inc` | tests-only | — | 1: `Message::SearchableTest#test_bounded_search_keeps_older_reachable_hits_behind_inaccessible_matches` | 139.5 s |
| `app/models/message/searchable.rb:29:63:eq-ne` | tests-only | — | 3: `Message::SearchableTest#test_bounded_search_keeps_older_reachable_hits_behind_inaccessible_matches`, `SearchesControllerTest#test_finding_reachable_messages` … | 138.9 s |
| `app/models/message/searchable.rb:32:18:lt-gt` | tests-only | — | 1: `Message::SearchableTest#test_bounded_search_keeps_older_reachable_hits_behind_inaccessible_matches` | 139.2 s |
| `app/models/message/searchable.rb:32:18:lt-le` | neither | — | 0 | 139.1 s |
| `app/models/message/searchable.rb:54:65:or-and` | tests-only | — | 3: `Message::SearchableTest#test_a_new_attachment_replaces_the_old_file_name_in_the_index`, `Message::SearchableTest#test_message_body_is_indexed_and_searchable` … | 139.1 s |
| `app/models/opengraph/fetch.rb:33:81:eq-ne` | tests-only | — | 30: `Opengraph::FetchTest#test_#fetch_document_discards_other_content_types`, `Opengraph::FetchTest#test_#fetch_document_does_not_follow_redirects_to_private_networks` … | 139.2 s |
| `app/models/opengraph/fetch.rb:69:45:plus-minus` | tests-only | — | 2: `Opengraph::FetchTest#test_#fetch_document_ignores_large_responses_that_were_lying_about_their_content_length`, `Opengraph::FetchTest#test_#fetch_document_ignores_large_responses_that_were_missing_their_content_length` | 139.0 s |
| `app/models/opengraph/fetch.rb:7:18:const-inc` | neither | — | 0 | 138.8 s |
| `app/models/opengraph/fetch.rb:84:28:eq-ne` | tests-only | — | 16: `Opengraph::FetchTest#test_#fetch_document_discards_other_content_types`, `Opengraph::FetchTest#test_#fetch_document_fetches_valid_HTML` … | 139.9 s |
| `app/models/opengraph/fetch.rb:88:35:le-lt` | neither | — | 0 | 139.0 s |
| `app/models/opengraph/metadata/fetching.rb:63:69:ne-eq` | tests-only | — | 2: `UnfurlLinksControllerTest#test_create_for_twitter.com`, `UnfurlLinksControllerTest#test_create_for_x.com` | 138.7 s |
| `app/models/pixel_limit.rb:11:69:gt-ge` | tests-only | — | 1: `Message::AttachmentTest#test_creating_a_message_makes_no_thumbnail_of_an_image_with_more_pixels_than_the_limit` | 138.1 s |
| `app/models/pixel_limit.rb:11:6:drop-not` | tests-only | — | 33: `AccountTest#test_logo_variant_is_a_resized_variant_of_a_variable_logo`, `Accounts::CustomEmojisControllerTest#test_a_name_taken_by_someone_adding_the_same_emoji_at_the_same_moment_says_why` … | 138.0 s |
| `app/models/push/subscription.rb:14:33:true-false` | tests-only | — | 1: `Push::SubscriptionTest#test_rejects_blank_endpoint` | 138.6 s |
| `app/models/push/subscription.rb:32:62:const-inc` | tests-only | — | 17: `Push::SubscriptionTest#test_accepts_all_permitted_push_service_domains`, `Push::SubscriptionTest#test_delivery_sends_with_the_pinned_endpoint_ip` … | 138.8 s |
| `app/models/push/subscription.rb:32:66:and-or` | tests-only | — | 2: `Push::SubscriptionTest#test_delivery_is_skipped_for_a_non-permitted_host_even_when_it_resolves_publicly`, `Push::SubscriptionTest#test_delivery_is_skipped_for_a_permitted_host_on_a_non-default_port` | 138.0 s |
| `app/models/push/subscription.rb:44:32:ne-eq` | tests-only | — | 13: `Push::SubscriptionTest#test_accepts_all_permitted_push_service_domains`, `Push::SubscriptionTest#test_rejects_endpoint_on_a_non-default_port` … | 138.1 s |
| `app/models/push/subscription.rb:46:30:ne-eq` | tests-only | — | 12: `Push::SubscriptionTest#test_accepts_all_permitted_push_service_domains`, `Push::SubscriptionTest#test_rejects_endpoint_on_a_non-default_port` … | 139.2 s |
| `app/models/push/subscription.rb:48:12:drop-not` | tests-only | — | 11: `Push::SubscriptionTest#test_accepts_all_permitted_push_service_domains`, `Push::SubscriptionTest#test_rejects_endpoint_that_resolves_to_link-local_IP_(AWS_IMDS)` … | 139.4 s |
| `app/models/push/subscription.rb:58:13:eq-ne` | tests-only | — | 5: `Push::SubscriptionTest#test_delivery_is_skipped_for_a_non-permitted_host_even_when_it_resolves_publicly`, `Push::SubscriptionTest#test_rejects_endpoint_whose_host_only_suffix-matches_a_permitted_host` … | 139.1 s |
| `app/models/record_cache.rb:17:106:eq-ne` | tests-only | — | 4: `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page`, `RecordCacheTest#test_a_commit_while_loading_records_prevents_admission_under_the_old_epoch` … | 138.5 s |
| `app/models/record_cache.rb:5:78:drop-not` | tests-only | — | 8: `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page`, `Messages::BoostsControllerTest#test_index_looks_up_the_boosters_of_all_boosts_at_once` … | 138.9 s |
| `app/models/response_cache.rb:33:46:eq-ne` | tests-only | — | 9: `CachedResponsesTest#test_a_reused_page_carries_the_same_enforcing_policy,_with_no_nonce`, `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page` … | 138.1 s |
| `app/models/response_cache.rb:47:24:plus-minus` | tests-only | — | 1: `ResponseCacheTest#test_byte_budget_evicts_oldest_and_bypasses_oversized_entries_and_keys` | 140.4 s |
| `app/models/response_cache.rb:48:27:gt-ge` | neither | — | 0 | 139.9 s |
| `app/models/response_cache.rb:51:36:eq-ne` | tests-only | — | 9: `CachedResponsesTest#test_a_reused_page_carries_the_same_enforcing_policy,_with_no_nonce`, `CachedResponsesTest#test_a_session_signed_out_by_a_password_change_isn't_served_from_a_cached_snapshot_or_page` … | 139.1 s |
| `app/models/response_cache.rb:54:26:and-or` | tests-only | — | 2: `CachedResponsesTest#test_all_four_read_actions_reuse_completed_pages`, `CachedResponsesTest#test_gzip_bytes_are_reused_and_identity_negotiation_stays_separate` | 139.8 s |
| `app/models/response_cache.rb:54:36:plus-minus` | tests-only | — | 1: `ResponseCacheTest#test_byte_budget_evicts_oldest_and_bypasses_oversized_entries_and_keys` | 140.2 s |
| `app/models/response_cache.rb:54:43:gt-ge` | neither | — | 0 | 140.1 s |
| `app/models/response_cache.rb:82:62:true-false` | neither | — | 0 | 139.2 s |
| `app/models/response_cache.rb:84:38:const-inc` | neither | — | 0 | 139.6 s |
| `app/models/response_cache.rb:91:17:const-inc` | neither | — | 0 | 139.2 s |
| `app/models/room/messages_count.rb:80:63:const-inc` | tests-only | — | 10: `Room::MessagesCountLifecycleTest#test_ensure!_installs_missing_triggers_and_keeps_accurate_counts`, `Room::MessagesCountLifecycleTest#test_foreign_SQLite_connections_keep_the_counter_in_step` … | 139.2 s |
| `app/models/room/messages_count.rb:94:61:plus-minus` | tests-only | — | 1: `Room::MessagesCountLifecycleTest#test_foreign_SQLite_connections_keep_the_counter_in_step` | 139.5 s |
| `app/models/search.rb:16:58:const-inc` | tests-only | — | 1: `Messages::ByBotsControllerTest#test_index_pages_through_older_messages_with_the_Link_header` | 139.4 s |
| `app/models/sound.rb:35:67:const-inc` | tests-only | — | 1: `WebPush::ConnectionsTest#test_a_connection_the_push_service_closed_while_idle_is_replaced,_and_the_push_sent_once` | 139.5 s |
| `app/models/sound.rb:38:70:const-inc` | neither | — | 0 | 138.3 s |
| `app/models/sound.rb:40:69:const-inc` | neither | — | 0 | 140.9 s |
| `app/models/sound.rb:42:58:const-inc` | neither | — | 0 | 139.2 s |
| `app/models/sound.rb:42:71:const-inc` | neither | — | 0 | 139.7 s |
| `app/models/sound.rb:44:67:const-inc` | neither | — | 0 | 141.8 s |
| `app/models/sound.rb:44:80:const-inc` | neither | — | 0 | 139.4 s |
| `app/models/sound.rb:45:72:const-inc` | neither | — | 0 | 139.7 s |
| `app/models/sound.rb:49:77:const-inc` | neither | — | 0 | 139.2 s |
| `app/models/sound.rb:68:74:const-inc` | neither | — | 0 | 140.7 s |
| `app/models/sound.rb:80:57:const-inc` | neither | — | 0 | 139.4 s |
| `app/models/sound.rb:84:57:const-inc` | neither | — | 0 | 138.2 s |
| `app/models/sound.rb:84:70:const-inc` | neither | — | 0 | 139.1 s |
| `app/models/user/avatar.rb:6:53:const-inc` | neither | — | 0 | 139.2 s |
| `app/models/user/avatar.rb:6:58:const-inc` | neither | — | 0 | 139.3 s |
| `app/models/user/avatar.rb:9:36:true-false` | tests-only | — | 7: `Accounts::BotsControllerTest#test_create_and_update_with_an_avatar_over_the_pixel_limit`, `FirstRunsControllerTest#test_create_with_an_avatar_over_the_pixel_limit_creates_nothing` … | 139.3 s |
| `app/models/user/role.rb:9:46:or-and` | both | `message.edit.creator_allowed` (replay) | 9: `Accounts::CustomEmojisControllerTest#test_index_lists_every_emoji_by_name,_with_a_remove_button_only_on_the_ones_you_can_remove`, `Accounts::CustomEmojisControllerTest#test_people_remove_their_own_emoji,_and_admins_remove_any` … | 60.8 s |
| `app/models/webhook.rb:72:29:and-or` | tests-only | — | 4: `WebhookTest#test_delivery_with_a_blank_text_reply_posts_nothing`, `WebhookTest#test_delivery_with_an_empty_attachment_reply_posts_nothing` … | 136.5 s |
| `app/models/webhook.rb:84:25:and-or` | tests-only | — | 1: `WebhookTest#test_delivery_with_OK_attachment_reply` | 137.9 s |
| `app/models/webhook.rb:88:53:and-or` | tests-only | — | 12: `User::BotTest#test_deliver_message_by_webhook`, `WebhookTest#test_delivery` … | 132.4 s |

Outcomes: both 11, laws-only 3, neither 67, tests-only 69

| law family | mutants caught |
|---|---|
| `no_server_error` | 8 |
| `cache.transparent` | 1 |
| `scoped.current_user.type` | 1 |
| `room.create.restricted` | 1 |
| `boosts.message.touch` | 1 |
| `presence.closed` | 1 |
| `presence.counts_tabs` | 1 |
| `message.edit.creator_allowed` | 1 |

| test file | mutants caught |
|---|---|
| `test/controllers/cached_responses_test.rb` | 19 |
| `test/controllers/users/profiles_controller_test.rb` | 12 |
| `test/controllers/rooms_controller_test.rb` | 9 |
| `test/controllers/users/push_subscriptions_controller_test.rb` | 9 |
| `test/controllers/messages_caching_test.rb` | 9 |
| `test/controllers/accounts/custom_emojis_controller_test.rb` | 8 |
| `test/models/message/playable_video_test.rb` | 8 |
| `test/controllers/fragment_cache_test.rb` | 7 |
| `test/models/push/subscription_test.rb` | 7 |
| `test/controllers/autocompletable/custom_emojis_controller_test.rb` | 6 |
| `test/controllers/messages_controller_test.rb` | 6 |
| `test/integration/content_security_policy_test.rb` | 6 |
| `test/controllers/video_playback_test.rb` | 6 |
| `test/controllers/unfurl_links_controller_test.rb` | 6 |
| `test/controllers/messages/by_bots_controller_test.rb` | 6 |
| `test/models/message/searchable_test.rb` | 6 |
| `test/controllers/searches_controller_test.rb` | 5 |
| `test/controllers/messages/boosts_controller_test.rb` | 5 |
| `test/controllers/users/sidebars_controller_test.rb` | 5 |
| `test/controllers/users_controller_test.rb` | 5 |
| `test/helpers/content_filters_test.rb` | 5 |
| `test/helpers/messages_helper_test.rb` | 5 |
| `test/models/message/attachment_test.rb` | 5 |
| `test/controllers/accounts/users_controller_test.rb` | 4 |
| `test/controllers/autocompletable/users_controller_test.rb` | 4 |
| `test/controllers/users/email_address_changes_controller_test.rb` | 4 |
| `test/controllers/accounts_controller_test.rb` | 4 |
| `test/controllers/fetch_metadata_test.rb` | 4 |
| `test/controllers/users/email_verifications_controller_test.rb` | 4 |
| `test/controllers/rooms/opens_controller_test.rb` | 4 |
| `test/controllers/accounts/bots_controller_test.rb` | 4 |
| `test/controllers/users/avatars_controller_test.rb` | 4 |
| `test/controllers/rooms/closeds_controller_test.rb` | 4 |
| `test/controllers/rooms/refreshes_controller_test.rb` | 4 |
| `test/controllers/sessions_controller_test.rb` | 4 |
| `test/controllers/accounts/logos_controller_test.rb` | 4 |
| `test/controllers/concerns/block_banned_requests_test.rb` | 4 |
| `test/models/account_test.rb` | 4 |
| `test/models/import/slack_test.rb` | 4 |
| `test/models/import/discord_test.rb` | 4 |
| `test/models/webhook_test.rb` | 4 |
| `test/models/response_cache_test.rb` | 4 |
| `test/controllers/accounts/join_codes_controller_test.rb` | 3 |
| `test/controllers/sessions/transfers_controller_test.rb` | 3 |
| `test/controllers/accounts/custom_styles_controller_test.rb` | 3 |
| `test/controllers/rooms/involvements_controller_test.rb` | 3 |
| `test/controllers/welcome_controller_test.rb` | 3 |
| `test/controllers/active_storage_authentication_test.rb` | 3 |
| `test/controllers/rooms/directs_controller_test.rb` | 3 |
| `test/controllers/users/bans_controller_test.rb` | 3 |
| `test/controllers/sessions/password_resets_controller_test.rb` | 3 |
| `test/controllers/accounts/bots/keys_controller_test.rb` | 3 |
| `test/controllers/accounts/imports_controller_test.rb` | 3 |
| `test/controllers/accounts/imports/retries_controller_test.rb` | 3 |
| `test/controllers/first_runs_controller_test.rb` | 3 |
| `test/models/message/creation_test.rb` | 3 |
| `test/models/membership_test.rb` | 3 |
| `test/models/opengraph/fetch_test.rb` | 3 |
| `test/channels/room_messages_channel_test.rb` | 2 |
| `test/controllers/messages/boosts/by_bots_controller_test.rb` | 2 |
| `test/controllers/qr_code_controller_test.rb` | 2 |
| `test/models/room/push_test.rb` | 2 |
| `test/models/import/writer_test.rb` | 2 |
| `test/models/message_test.rb` | 2 |
| `test/models/custom_emoji_test.rb` | 2 |
| `test/controllers/active_storage_processed_representations_test.rb` | 2 |
| `test/models/opengraph/location_test.rb` | 2 |
| `test/models/opengraph/metadata_test.rb` | 2 |
| `test/models/user/avatar_test.rb` | 2 |
| `test/models/record_cache_test.rb` | 2 |
| `test/models/room/messages_count_lifecycle_test.rb` | 2 |
| `test/models/account/joinable_test.rb` | 1 |
| `test/models/import_test.rb` | 1 |
| `test/models/message/mentionee_test.rb` | 1 |
| `test/lib/rails_ext/actiontext_opengraph_embeds_test.rb` | 1 |
| `test/helpers/rich_text_helper_test.rb` | 1 |
| `test/channels/presence_channel_test.rb` | 1 |
| `test/models/import/download_test.rb` | 1 |
| `test/lib/web_push/pool_test.rb` | 1 |
| `test/models/room/messages_count_test.rb` | 1 |
| `test/models/room/messages_count_tasks_test.rb` | 1 |
| `test/lib/web_push/connections_test.rb` | 1 |
| `test/models/user/role_test.rb` | 1 |
| `test/models/user/bot_test.rb` | 1 |

## How the results were produced

On rubix2, with a copy of this repo, `.work/rails` (the clone of `b48ff19` with its
assets precompiled), `.work/gen` and `.work/seed`:

    driver/prun.py --n 12 --out .work/par/clean --examples 3 --spe 50 --seed0 1
    driver/prun.py --n 12 --out .work/par/replay-base --replay .work/par/clean --seed0 1
    driver/fidelity.py .work/par/clean .work/par/replay-base
    mutants/score.py --clean .work/par/clean --baseline .work/par/baseline.json --set hand --law-lanes 2 --test-lanes 2 --test-workers 4
    mutants/score.py ... --set mech ...
    mutants/rescore.py hand|mech   # then score.py --only the ids it prints
    mutants/report.py hand|mech

Scaling: `driver/prun.py --n N --examples 3 --spe 50 --no-sweep --seed0 100`. The
per-mutant results, merged reports, test logs and phase logs are copied to
`.work/rubix2/` (not committed). The repros: `driver/repro.py --app <fresh clone>`.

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

* **Wall clock.** This round ran from 18:05 to about 03:30, roughly 9.5 hours. About
  2.5 hours went to Mac runs that the sleep and harness problems made unusable. The
  final pipeline on rubix2 took 3 h 11 min (00:06–03:17): the clean run 99 s, the
  baseline replay 98 s, hand-planted scoring 17 min, mechanical scoring 2 h 46 min,
  rescoring 5 min.
* **CPU.** A clean run is 99 s at a load of about 1.8, roughly 3 CPU-minutes. During
  scoring the 1-minute load on rubix2 was 16–18 while the test lanes ran, so at most
  about 16 cores for roughly 1.3 hours. After that only the law lanes ran (24
  instances, a load of about 5–6 judging from the scaling runs). That is an upper
  bound of roughly 30–35 core-hours, mostly Puma and `bin/rails test`. Per mutant:
  40–150 s of law wall time on 12 instances, plus 15–25 s of `bin/rails test` with 4
  workers.
* **Agent tokens.** Not measured. A rough estimate for this round is 1–2 million input
  tokens (mostly re-read context) and about 80–120 thousand output tokens. Treat it
  as an order of magnitude.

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
| `driver/lawdriver.py` (target-agnostic driver core) | 520 |
| `driver/campfire.py` (Campfire vocabulary) | 992 |
| `driver/run.py`, `prun.py`, `fidelity.py`, `repro.py` | 143 + 305 + 50 + 228 |
| `adapters/rails.py` | 203 |
| `mutants/` (hand list, sampler, scorer, report) | 291 + 97 + 258 + 81 + 47 |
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
