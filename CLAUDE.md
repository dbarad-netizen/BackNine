# BackNine — working doctrine

Read this before touching anything. It is the distilled cost of two months of
mistakes. Every rule here was paid for with a wrong number on someone's phone.

BackNine is a weekly health league for anyone with a wearable and a small
group to play with — friends or family (audience widened 2026-12-10; it began
as "a healthspan app for men 50+", and two of the four most consistent players
turned out to be David's nephew and niece). Golf is the voice, not the market:
nobody joined because of golf. Never write copy, prompts or Coach Al rules
that assume the player is a man or over 50; age and sex come from the profile.
Built by David B. (58) for his own foursome. Frontend: Next.js on Vercel (`frontend/`, www.backnine.health),
wrapped in Capacitor for iOS (TestFlight). Backend: FastAPI on Render
(`backend/`, backnine-hu60.onrender.com). Database: Supabase Postgres
(project `xazmwpozsmbrqoulizyn`). Coach Al = Claude via the Anthropic API.

## What the product is

- **The text is the product; the app is the back office.** A Monday-morning
  final card (Letterman × Berman voice), a Wednesday "Making the Turn" (moved from Tuesday 2026-12-01: one full
  day on the card is not a turn) and a
  Friday game plan drive the foursome. The app is where the stakes live
  (Coffee Tab) and where you go when the text makes you curious.
- **The week closes Monday 6 AM Pacific, not Sunday afternoon.** A Sunday
  4 PM card posted the score with a seventh of the week still being played.
  `_maybe_close_week` (in the 20-min loop) freezes `coffee_ledger.
  final_standings` once Sunday is complete; the Monday text and the
  `/league?w=<last Monday>` link read that frozen card. Never read a week
  as final before `closed_at` is set. `LEAGUE_TZ` is the clock.
- **The competition is the hook.** The Weekly League plays *strokes gained*
  against each player's own usual (`strokes.py`, since 2026-11-20): steps,
  activity, sleep hours and bedtime, each measured against the eight weeks
  before Monday, capped at ±6 a week, building day by day. Net = the sum;
  fewest strokes gained buys the coffee. It replaced Health Span net-of-par
  because a health score must have ceilings and a game must not — David sat
  at the ceiling on three of four bands 29 days out of 29, so the whole
  contest was bedtime. Health Span stays as the health number; it no longer
  decides the League. Eight weeks, not four: a four-week usual let one bad
  month pay out for three weeks (backtested). `compute_par` remains in
  `leagues.py` for reference only.
- **A league is a group, and a player can be in several** (`league_groups`,
  `league_group_members`, since 2026-12-10). Before this there was a single
  league: everyone who opened the app landed on David's card, which cannot
  survive a second group of friends. One-league-per-player lasted an hour
  (David: "that isn't a good feature or bug") — the family card and the
  friends card are different fields. Strokes are scored against your own
  usual, so a player's net is the same on every card; only the company
  differs. League 1 is the founding league ("David's League").
  `leagues.tier` carries the league group id; `league_live_standings` and
  `coffee_ledger` have one row per week PER LEAGUE (`league_id`). The
  roster's source of truth is `league_group_members`; weekly
  `league_members` rows are synced from it (`lg.sync_week_roster`).
  A newcomer joins the league of whoever invited them (`lg.ensure_league`);
  with no inviter they get a league of their own (`auto_created`, discarded
  if an invite lands afterwards). An invite link is `/?ref=CODE.<league id>`
  and joins THAT league without touching the accepter's others. League
  endpoints take `?league=`; a league the caller is not in falls back to
  their main card — never to someone else's. The 20-minute loop writes
  standings for leagues of two or more; solo leagues are computed when
  their owner opens the app. Only the founding league has a weekly text and
  a push — every other league's "text" is the Share card image
  (`LeagueShare.tsx`), which shows first names and nets only.
- **The doctor layer is the receipt, not the hook.** Oura ships lab upload
  and clinicians now. Don't invest in it as a differentiator.
- **Cross-device is the moat.** Oura, Apple Watch, phone-only, (WHOOP via
  Apple Health). Anything that only works for one device is against the
  product.

## Scoring doctrine

- **Sensors drive scores; logging never does.** The Health Span score
  (`healthspan.py`) is sleep hours, sleep timing, steps, active days — from
  wearables only. Meals, meds, check-ins, the Food Plan: cards and Coach Al
  context, never the score or the League.
- **Oura wins over Apple Health for Oura users.** Never borrow AH sleep for an
  Oura user because the session detail is late. "Oura user" = any Oura rows in
  the cache (`_has_oura_cache`), not a session token.
- **Honest labels over confident wrong numbers.** `≈` for estimated, "Early
  read" for provisional, "Waiting on Oura" when today has no row, "Last scored
  Oct 8" when the anchor is behind the user's real date. Never show
  yesterday's numbers under today's date.
- **Medals and head-to-heads compare the same calendar day only.** Steps and
  activity are judged on the last complete day; sleep on today once scored.
  The Health Span score follows the same rule: when scoring the live today
  (`compute(..., live=True)`), steps and active days use the seven days
  ending yesterday — at 7:38 AM today's 8 steps were being averaged in as a
  full day (2026-11-08). Backfills and the Monday close pass `live=False`.
- **A baseline reset is a physiological discontinuity** (`baseline.py`).
  David started CPAP 2026-08-03; pre-CPAP HRV was apnea-inflated and is not
  a baseline. `oura_cache.get_days()` nulls HRV/RHR before the reset for every
  comparative consumer; pass `raw=True` only for the pre/post note and the
  history chart. The readiness override fires only when BackNine > Oura by
  8+ within 60 days of the reset (Oura-too-high is never the failure mode).
- **The week is a bank account** (`week_pace.py`, "Your week vs par" on the
  League card). Sunday's score is built from Mon–Sun only, so the pace view
  shows what's banked, a same-pace projection, and what the days left need.
  Par is the only target line — never add a second "maintenance" band.
- **Show your math.** Every score has an "Under the hood" or tap-to-see-bands.
  Competitor facts on the landing page are dated and re-checked quarterly.

## Coach Al doctrine (`briefing.py`, `chat.py`, `ai_context.py`)

- **Only things with a face in the app.** No ghost features: if a card was
  killed, Coach Al must never mention it (the prediction game, the forecast,
  Pulse feed, insights, recap, visit prep are all dead). Audit
  `ai_context.build()` keys when you remove a surface.
- **Notice, don't assign** (David 2026-11-08: "Coach Al is nagging at me
  rather than supporting me"). Coach Al is the guy in the foursome who reads
  the data, not a trainer. A good week gets credit with no "but". Paragraph
  two is what to keep doing, or nothing; a change is floated as an option
  only when a number got worse in the last two days, never two days running,
  never as a plan or "for the next two weeks". `briefing.voice_violations`
  bounces drafts with questions, orders, banned phrases ("the miss",
  "culprit", "protect"), physiology words, or more than four numbers.
- **A briefing is only as good as the night it read** (2026-11-14: Oura
  published a 5.2 h session when David woke at 4 AM; the briefing called it
  his shortest night ten minutes before the full 8.1 h / sleep score 92
  arrived). The endpoint always pulls Oura live before writing; a night far
  shorter than usual with no sleep score is treated as not in yet; every
  briefing stores its `inputs` and regenerates itself (max twice a day) when
  the night's numbers change.
- **Plans live in Oura, not here.** Oura Advisor runs seven-day one-habit
  plans (Nov 2026). For Oura users only, Coach Al may point there in one
  clause when a change is worth floating, at most once a week. He never
  builds a plan himself, and never mentions Advisor to a non-Oura user.
- **The server remembers; the model doesn't** (2026-11-23: bedtime advice
  and the Advisor pointer two mornings running, plus an invented "say
  9:30"). "Never two days running" and "Advisor once a week" are enforced
  by `_briefing_change_gate` (reads the last week of `daily_briefings`),
  not by asking the model to check its past briefings. `voice_violations`
  also bounces an order anywhere in the text and any clock time that is
  not in the facts.
- **Count every model call** (2026-12-02, "burning through Coach credits"
  with nothing to say where). `ai_usage.py` wraps `Messages.create` and
  writes surface, model and tokens to `public.ai_usage`; read that table
  before guessing about cost. A briefing can take up to three model calls
  (draft, truncation retry, voice rewrite), so a stricter
  `voice_violations` costs money. Never regenerate what you already have:
  a briefing written before today's data landed is held in memory three
  hours, and a failed generation waits ten minutes before retrying.
- **Lead with what went right.** `_briefing_wins` hands Coach Al verified good
  news, ranked; the first sentence is the top win. 35–60 words on an ordinary
  day. He is never told to take it easy unless readiness is under 70.
- **Earn the open.** Verdict first, in coffee-shop words. At most four numbers;
  a "vs usual" comparison counts as two. No fractions ("two-thirds more"),
  no physiology-speak, no narrating internal rules to the reader. Bedtime
  facts and "rare for you" claims come precomputed (`_sleep_week_facts`);
  the model never estimates a range or a frequency itself.
- **The model does no arithmetic.** Comparisons ("5.2 h vs usual 7.3 h, −29%")
  are precomputed server-side and handed over.
- **Time order.** Yesterday's check-in mood was shaped by the night *before*
  yesterday. Last night's sleep can only speak to today.
- **Never invent a meal, a workout, or a sync state.** If data is missing say
  what's missing; never say "still syncing" as if the app failed.
- **Medical language:** "consistent with", never dose advice. Doctor decides.
- Sonnet 5 returns a ThinkingBlock first → always `ai_text.first_text()`;
  thinking eats max_tokens (briefing 1600, chat 2048); never cache an empty
  narrative; fallback chain to haiku/sonnet-4-6 with timeouts.

## Data plumbing doctrine

- **The server owns the clock.** Nothing depends on a user opening the app:
  in-process Oura refresh every 20 min (`_start_inproc_oura_refresh`), Health
  Span snapshot for yesterday + today in the same loop
  (`_snapshot_healthspan_all`), HealthKit *background delivery* on iOS
  (`BackgroundHealthSync.swift`). GitHub Actions cron is best-effort (it
  dropped ~85% of runs) — use it only as an alarm that goes red.
- **The stale-Oura alarm is for players on a league card** (2026-12-14). The
  hourly GitHub run goes red when an active user's cache is over six hours
  old. "Active" used to mean any cache write in 30 days, and the server's own
  refreshes are cache writes, so an account unopened since June stayed
  "active" until its Oura authorization lapsed and then emailed David hourly.
  Now it also requires membership of a league of two or more.
- **The backend records its own failures in `public.ops_events`**
  (2026-12-28). When the Oura refresh leaves someone stale, the per-user
  report (which user, which error) is written there, at most every 30
  minutes. Read it before guessing: `select created_at, detail from
  ops_events order by created_at desc limit 5;`
- **Oura's document endpoints treat `end_date` as exclusive** and Render runs
  on UTC, so `end_date` must be tomorrow or today's sleep session only arrives
  at 5pm Pacific. Daily endpoints are inclusive. (`oura.py`)
- **Split nights are summed; overlapping sessions are not.** Oura sometimes
  returns a reprocessed copy of the same night next to the original
  (2026-11-17: two 7.3 h `long_sleep` records → 14.9 h). `parse_oura_data`
  drops any session whose time in bed mostly overlaps a longer one.
- **Oura refresh tokens are single-use.** Central store
  (`oura_connections` for text ids, `wearable_connections` for UUIDs); adopt
  newer tokens, retry with the central one, persist to both, force-refresh on
  401 — and surface 401s, never treat them as "empty data".
  Only the central store's refresh token is ever presented to Oura
  (2026-12-28: David signed in again through Oura; within ten minutes the
  new tokens were dead — access 401, refresh 400 — with no refresh of ours
  on record, while another device still carried the previous pair). A
  session's own copy is used only when the central store has no row. A
  device whose access token differs from the central one adopts the central
  one; it does not refresh.
- **An Oura sign-in code is redeemed once, and the callback refuses
  replays** (2026-12-29). The day after the fix above, Cyndi's fresh
  sign-in died the same way, so stale devices were not the cause (that
  change stays; it is correct anyway). What both failures share: a new
  sign-in, then access 401 + refresh 400 within half an hour, with no
  refresh of ours. `/auth/oura/callback` used to exchange whatever `code`
  arrived, even with a `state` it no longer held; a reloaded callback URL
  re-sends the code, and OAuth servers revoke every token issued from a
  code presented twice. The callback now exchanges only for a known,
  unused, under-15-minute state, and writes `oura_callback_replay_blocked`
  to `ops_events` when it turns one away — that row is the proof to look
  for. Not yet proven as the cause.
- **Supabase: every new table gets `GRANT … TO service_role` in the same
  migration** (Data API no longer auto-grants). The browser never talks to
  Supabase; only Render does.
- **`device_readings.recorded_at` ("first seen") is the best debugger** you
  have for "when did this number actually arrive".
- **Speed is a feature** (David 2026-11-03: "speed could be a killer").
  `readcache.py` memoises `oura_cache.get_days` and `apple_health.get_data`
  for 60 s (writes invalidate the user); never add a per-row HTTP write
  (batch via `device_readings.upsert_batch`); sync Supabase calls inside
  async code go through `asyncio.to_thread`. Every API response carries
  `Server-Timing: app;dur=…`; requests over 2 s log as `slow request`.
  The client paints from cache first (dashboard 24 h, briefing today).
- **One person, one account** (2026-12-25: Cyndi signed in with Apple,
  tapped "Connect Oura" and came back as a second account — her name on
  one, her data on the other). Every in-app Oura button goes through
  `api.connectOura()`, which gets a one-time ticket
  (`/api/auth/oura-link-ticket`) so `/auth/oura` links the ring to the
  signed-in account. Never link to `/auth/oura` directly, never trust a bare
  `link_user_id` (a player's id is visible to every friend; it once let
  anyone attach a ring to that account and be signed in as them), and never
  treat the session cookie as intent to link (shared computers). If the ring
  already belongs to another account and the signed-in one has no data, the
  callback folds the empty account into the ring's
  (`_merge_empty_account_into`: identities, name, leagues, friendships).
- Mixed user id types: Oura users are `oura_…` text ids, Supabase-auth users
  are UUIDs. `profiles.id` is a UUID FK to auth.users; `user_profiles.user_id`
  is text.
- HealthKit: sum per source, union sleep intervals per source, then MAX across
  sources — never add sources together. The native sync mirrors
  `healthkit.ts` exactly; keep them in lockstep. Workouts are events
  (`HealthKitWorkouts.swift` → `/api/apple-health/workouts`), same shape as
  the Oura `/workout` import; device-detected rows under 30 min never make
  an active day on their own.
- **A bulk upsert writes NULL for every key a row lacks.** The Apple Health
  quick sync sends 30 days of rows where only the last 7 carry steps and the
  last 14 carry sleep; upserted as one batch, each sync erased everything
  older (found 2026-11-20: Chris blank before Nov 11). Group rows by their
  key set and upsert each shape separately (`apple_health_import_aggregated`,
  `oura_cache.store_days`). The fix shipped with a one-time 90-day resync
  (`FIRST_SYNC_DONE_KEY` bumped to `_v2`).
- **Never swallow an insert error.** The Oura workout import failed on every
  batch for months (float into an integer column) and returned 0 quietly.
  Log it; `recorded_at`/`logged_at` tell you when a row actually arrived.

## Build gates (the sandbox can't run `next build` or install packages)

- `cd frontend && npx tsc --noEmit -p .` must pass.
- `cd backend && python3 -m py_compile *.py` must pass.
- Swift is compiled only by Xcode on David's Mac.
- `useSearchParams` needs Suspense — read `window.location` instead.

## Deploy flow

- Claude edits files in the repo; David commits and pushes; Render and Vercel
  auto-deploy from `main` (iOS needs an Xcode archive → TestFlight).
- Never paste secrets in chat. Keys live in Render env vars; the APNs `.p8`
  was once committed by mistake (revoked 2026-10-26) — `*.p8` is now ignored.
- Cowork scheduled tasks compose the Monday/Wednesday/Friday texts from
  Supabase. Claude cannot edit the live tasks, so each task holds only a
  short loader (`docs/scheduled-texts/loader-*.md`, pasted once) that reads
  its prompt from `public.text_prompts`. The prompts live in
  `backend/text_prompts/*.md` and are synced to that table on every backend
  deploy (`_sync_text_prompts`): edit the file, push, done — never ask David
  to paste a prompt again. They do no arithmetic: the
  20-minute loop writes finished standings to `league_live_standings`
  (`_write_live_standings`) and the Monday close freezes
  `coffee_ledger.final_standings`; the prompts read those rows. Every query
  in them is pinned to `league_id = 1`. They carry
  the roster (David, Chris, Josh, Jenna, Cyndi as of 2026-12-25) — update them when
  a player joins/leaves or the standings row changes shape.
  Each prompt opens with THE CLOCK: the date comes from
  `now() at time zone 'America/Los_Angeles'`, never the UTC server date —
  at 4 PM Pacific UTC is already tomorrow (2026-11-13: "It's Saturday
  already", and a half-played Friday scored as a full day).

## People (ids in `user_profiles`)

- David — `oura_6c-…` (Oura; CPAP reset 2026-08-03; amlodipine note).
- Chris — `11ed8938-…` (Apple Watch; profile name "Gantler", always write
  Chris). His old Oura account `oura_267b…` is dead — don't friend it.
- Josh — `oura_2d14…` (Oura).
- Jenna — `oura_9fda…` (Oura; David's niece, Josh's sister, joined
  2026-11-08; profile name "Jenna B").
- Cyndi — `oura_cb-210f…` (Oura; David's sister-in-law, mother of Josh and
  Jenna, joined 2026-12-25; "she"). Her Apple sign-in resolves to this
  account; the UUID account `78ed8dd5-…` ("CyndiB") is the empty duplicate
  from the sign-up bug — don't friend it or put it on a card.
- Gio — `32dd8c69-…` (joined 2026-12-14, in David's League, no wearable
  connected yet; pronoun not given — write "Gio" or "they").
- Demo accounts for App Review: Sam Demo
  (`26082f46-…`) and Pat Demo (`a0000000-…de01`), rolled forward daily.
- Name David as "David B." on anything public. Never his full surname.

## Voice

- The Monday final card: Letterman dry + Berman play-by-play, golf as the
  house metaphor, affectionate trash talk at the lower net, backhanded
  compliment to the leader, no exclamation points, ends with the tagged
  `Full board:` link.
- Texts obey the Coach Al number rules: one number per player's read,
  rounded like a person talks ("7.6 hours", "8,700 a day", "six days out
  of seven"), never a bedtime "spread" in minutes, never decimals past one
  place, the joke lands on the number. The 2026-11-03 Tuesday text
  ("5.95 hours", "130-minute bedtime spread") is the counter-example.
- Copy on the site promises only what has a face in the app.
- The door is open to anyone, but the pitch stays specific: "a weekly league
  for you and your group, scored by your watch". The landing page leads with
  the League; the doctor layer sits below it. Texts carry a PRONOUNS line
  (Jenna and Cyndi are "she"; unknown players are named or "they").
