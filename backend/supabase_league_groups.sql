-- League groups (2026-12-10): each group of friends has its own League card.
--
-- PHASE 1 was applied on 2026-12-10 (migration `league_groups_phase1`):
--   league_groups, league_group_members (seeded: league 1 = "David's League"
--   with everyone on that week's card), leagues.tier widened to integer and
--   its 1..6 check dropped (tier now carries the league group id),
--   league_live_standings.league_id + coffee_ledger.league_id (default 1),
--   and unique (week_start, league_id) on both, ALONGSIDE the old
--   one-row-per-week keys so the previously deployed code kept working.
--
-- PHASE 2 — run only AFTER the backend that writes
-- on_conflict="week_start,league_id" is live on Render. Until it runs, a
-- second league cannot store standings or a final card for a week the
-- founding league already has.

alter table public.league_live_standings drop constraint if exists league_live_standings_pkey;
alter table public.league_live_standings add constraint league_live_standings_pkey primary key (week_start, league_id);
alter table public.league_live_standings drop constraint if exists league_live_standings_week_league_key;

alter table public.coffee_ledger drop constraint if exists coffee_ledger_week_start_key;

-- PHASE 2 was applied on 2026-12-10 (migration
-- `league_groups_phase2_and_multi_prep`), together with: unique
-- (user_id, league_group_id) on league_group_members and
-- league_groups.auto_created.
--
-- PHASE 3 — a player in several leagues. Run only AFTER the backend with
-- lg.add_member (check-then-insert, no on_conflict="user_id") is live.

alter table public.league_group_members drop constraint if exists league_group_members_pkey;
alter table public.league_group_members add constraint league_group_members_pkey primary key (user_id, league_group_id);
alter table public.league_group_members drop constraint if exists league_group_members_user_league_key;
