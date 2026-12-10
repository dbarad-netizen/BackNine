"""
Weekly Leagues — Duolingo-style auto-grouped competition for BackNine.

Every Mon–Sun week, each user is placed into the league at their tier (V1: tier
1 for everyone — no promotion yet). Leagues fill organically as users hit
/api/leagues/current during the week.

Ranking is by ENGAGEMENT POINTS, not steps — so it works for every user, not
just those with a wearable (Apple Health was never wired up, and not everyone
has Oura). Points reward the daily habits we want:

  • Daily check-in        +10  per day
  • Logged a workout      +20  for the first workout each day
                          +5   for the 2nd and 3rd workouts that day (cap)
                              → max 30 pts/day, 4th+ workouts don't score
  • Logged a meal          +5  per day with ≥1 meal
  • Logged a weigh-in      +5  per day with a weigh-in
  • Goal pace             +15  if active goal AND on/ahead of pace this week
                          +5   if active goal but behind pace (trying credit)
                              → one shot per week, requires goal to have
                              been active ≥4 of 7 days (activation guard)
  • Steps (tracker bonus)  +1  per 1,000 steps that week (Oura)

The workout tier rewards people who actually train hard (lifting + cardio
on the same day) without letting someone game the league by logging
"walk to the kitchen" eight times. The goal-pace bonus pulls the league
toward OUTCOMES not just activity — derived from the existing pace calc,
no self-reporting involved.

This gives even a user with zero friends and no wearable a live, refreshing
race — the cold-start fix for community.

Schema: supabase_leagues.sql (leagues + league_members).

This module is a thin Supabase wrapper. Callers (main.py) handle auth.
"""

import os
from datetime import date, timedelta
from typing import Optional
import logging

log = logging.getLogger(__name__)

import goals as gl


TIER_NAMES = {1: "Bronze", 2: "Silver", 3: "Gold", 4: "Platinum", 5: "Diamond", 6: "Legend"}


def _sb():
    from supabase import create_client
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL / SUPABASE_SERVICE_KEY not set")
    return create_client(url, key)


# ── League + membership upserts ───────────────────────────────────────────────

def _get_or_create_league(sb, tier: int, week_start: str, week_end: str) -> dict:
    res = sb.table("leagues").select("*").eq("tier", tier).eq("week_start", week_start).execute()
    if res.data:
        return res.data[0]
    try:
        ins = sb.table("leagues").insert({
            "tier": tier, "week_start": week_start, "week_end": week_end,
        }).execute()
        if ins.data:
            return ins.data[0]
    except Exception:
        pass  # likely a race — another request created it; refetch below
    res2 = sb.table("leagues").select("*").eq("tier", tier).eq("week_start", week_start).execute()
    return (res2.data or [{}])[0]


def _ensure_member(sb, league_id: str, user_id: str) -> None:
    res = sb.table("league_members").select("id").eq("league_id", league_id).eq("user_id", user_id).execute()
    if res.data:
        return
    try:
        sb.table("league_members").insert({"league_id": league_id, "user_id": user_id}).execute()
    except Exception:
        pass  # unique violation on race is fine


# ── Names + scoring ───────────────────────────────────────────────────────────

def _names_for(sb, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    try:
        res = sb.table("user_profiles").select("user_id, name").in_("user_id", ids).execute()
        return {r["user_id"]: ((r.get("name") or "").strip() or "Friend") for r in (res.data or [])}
    except Exception:
        return {}


# Engagement point values (see module docstring).
PTS_CHECKIN          = 10   # per day checked in
PTS_WORKOUT_FIRST    = 20   # first workout of the day
PTS_WORKOUT_EXTRA    = 5    # 2nd and 3rd workout the same day
WORKOUT_DAILY_CAP    = 3    # 4th+ workouts that day don't score
PTS_MEAL             = 5    # per day with ≥1 meal logged
PTS_WEIGHIN          = 5    # per day with a weigh-in (lowered from 10 — weigh-ins are
                            # quick to do; keeping scoring fair vs higher-effort actions
                            # like a workout or meal log)
PTS_PER_KSTEP        = 1    # per 1,000 steps that week (Oura tracker bonus)
PTS_GOAL_PACE_ON     = 15   # active goal on or ahead of pace (the win bucket)
PTS_GOAL_PACE_TRY    = 5    # active goal but behind / just-starting (trying credit)
GOAL_ACTIVATION_DAYS = 4    # goal must have been active ≥4/7 days this week

# Single source of truth for scoring categories. `map_key` is the key in the
# `_weekly_maps` dict; `key` is the public id used by the frontend grid. Order
# here is the column order shown in the "How scoring works" panel.
#
# Workouts use a TIERED formula: first/day = PTS_WORKOUT_FIRST, additional
# workouts that day (up to cap) = PTS_WORKOUT_EXTRA each. The category row
# carries a `tier` payload the frontend uses to render the rule clearly.
#
# Goal pace doesn't multiply count × per — it's a one-shot per-week bonus
# whose value depends on the user's pace status. The `tier` payload here is
# repurposed to carry the "trying" amount so the frontend can render the
# full rule ("+15 on pace · +5 behind"). The `per` is the on-pace number.
CATEGORIES = [
    {"key": "checkin",   "map_key": "checkins",  "label": "Daily check-in", "icon": "✅", "per": PTS_CHECKIN,        "per_unit": "day"},
    {"key": "workout",   "map_key": "workouts",  "label": "Workouts",       "icon": "💪", "per": PTS_WORKOUT_FIRST,  "per_unit": "first/day",
     "tier": {"extra_per": PTS_WORKOUT_EXTRA, "max_per_day": WORKOUT_DAILY_CAP}},
    {"key": "meal",      "map_key": "meals",     "label": "Log a meal",     "icon": "🍳", "per": PTS_MEAL,           "per_unit": "day"},
    {"key": "weighin",   "map_key": "weighins",  "label": "Log a weigh-in", "icon": "⚖️", "per": PTS_WEIGHIN,        "per_unit": "day"},
    {"key": "goal_pace", "map_key": "goal_pace", "label": "Goal pace",      "icon": "🎯", "per": PTS_GOAL_PACE_ON,   "per_unit": "week",
     "tier": {"behind_pts": PTS_GOAL_PACE_TRY}},
    {"key": "steps",     "map_key": "steps",     "label": "Steps (Oura)",   "icon": "👟", "per": PTS_PER_KSTEP,      "per_unit": "1k steps"},
]

# Column metadata for the frontend (no internal map_key). Include `tier` when
# the category has a tiered-points payload (currently just workouts) so the
# "How scoring works" panel can render the full rule.
def _meta_for(c: dict) -> dict:
    out = {k: c[k] for k in ("key", "label", "icon", "per", "per_unit")}
    if "tier" in c:
        out["tier"] = c["tier"]
    return out

CATEGORY_META = [_meta_for(c) for c in CATEGORIES]


def _distinct_dates_by_user(sb, table: str, ids: list[str], start: str, end: str) -> dict[str, set]:
    """Map user_id -> set of distinct dates with ≥1 row in `table` over the week."""
    out: dict[str, set] = {}
    try:
        res = (
            sb.table(table)
            .select("user_id, date")
            .in_("user_id", ids)
            .gte("date", start)
            .lte("date", end)
            .execute()
        )
        for r in (res.data or []):
            out.setdefault(r["user_id"], set()).add(str(r["date"]))
    except Exception:
        pass
    return out


def _workout_counts_by_user_date(sb, ids: list[str], start: str, end: str) -> dict[str, dict[str, int]]:
    """Map user_id -> {date: workout_count} over the week.

    Used instead of `_distinct_dates_by_user("training_workouts", …)` so the
    tiered points formula can give credit for the 2nd/3rd workout the same
    day. We still cap at WORKOUT_DAILY_CAP downstream.
    """
    out: dict[str, dict[str, int]] = {}
    try:
        res = (
            sb.table("training_workouts")
            .select("user_id, date")
            .in_("user_id", ids)
            .gte("date", start)
            .lte("date", end)
            .execute()
        )
        for r in (res.data or []):
            uid = r["user_id"]
            d = str(r["date"])
            out.setdefault(uid, {})[d] = out.setdefault(uid, {}).get(d, 0) + 1
    except Exception:
        pass
    return out


def _workout_points_for(per_date_counts: dict[str, int]) -> int:
    """Apply the tiered workout formula: first workout/day = PTS_WORKOUT_FIRST,
    next (WORKOUT_DAILY_CAP - 1) extras = PTS_WORKOUT_EXTRA each, 4th+ = 0."""
    total = 0
    for _date, n in (per_date_counts or {}).items():
        if n <= 0:
            continue
        total += PTS_WORKOUT_FIRST
        extras = min(n - 1, WORKOUT_DAILY_CAP - 1)
        if extras > 0:
            total += extras * PTS_WORKOUT_EXTRA
    return total


def _workout_scoring_sessions(per_date_counts: dict[str, int]) -> int:
    """How many workouts actually scored this week — capped at the daily limit.
    Shown as the "count" in the breakdown grid so users see why their points
    moved (e.g. 4 sessions this week = 1 day of 2 + 1 day of 1 + 1 day of 1)."""
    return sum(min(n, WORKOUT_DAILY_CAP) for n in (per_date_counts or {}).values() if n > 0)


def _weekly_steps_total(sb, ids: list[str], start: str, end: str) -> dict[str, int]:
    """Total Oura steps per user over the week (tracker bonus only — Apple
    Health is not wired up, so non-tracker users simply skip this bonus)."""
    totals: dict[str, int] = {}
    try:
        res = (
            sb.table("oura_daily_cache")
            .select("user_id, date, activity")
            .in_("user_id", ids)
            .gte("date", start)
            .lte("date", end)
            .execute()
        )
        for r in (res.data or []):
            uid = r["user_id"]
            steps = ((r.get("activity") or {}).get("steps")) or 0
            totals[uid] = totals.get(uid, 0) + int(steps or 0)
    except Exception:
        pass
    return totals


def _weekly_maps(sb, ids: list[str], start: str, end: str, today_iso: str = "") -> dict[str, dict]:
    """Raw per-user activity maps used for scoring (six batched reads now).
    Workouts map is {user_id: {date: count}} so the tiered formula can credit
    multi-workout days; other habits stay distinct-dates. Goal pace is a
    pre-computed {user_id: pts} map (5 or 15) keyed on the week's pace status.

    `today_iso` is the device-local "today" used for the goal-pace calc — pace
    is computed *as of today*, not as of `end` (which could be in the future
    if it's still mid-week). Falls back to `end` for callers that haven't
    been updated yet."""
    return {
        "checkins":  _distinct_dates_by_user(sb, "daily_checkins",   ids, start, end),
        "workouts":  _workout_counts_by_user_date(sb,                 ids, start, end),
        "meals":     _distinct_dates_by_user(sb, "nutrition_meals",  ids, start, end),
        "weighins":  _distinct_dates_by_user(sb, "nutrition_weight", ids, start, end),
        "steps":     _weekly_steps_total(sb,                          ids, start, end),
        "goal_pace": gl.pace_points_for_users(
            ids, start, today_iso or end, min_active_days=GOAL_ACTIVATION_DAYS,
        ),
    }


def _counts_by_cat(maps: dict, uid: str) -> dict[str, int]:
    """How many scoring units the user earned in each category this week.
    Habits = distinct days; steps = whole-thousands; workouts = total scoring
    sessions across the week (capped per day) so the breakdown grid surfaces
    the multi-workout days correctly. Goal pace = 1 if the user got the
    bonus this week (any value > 0), else 0 — surfaces as a binary mark in
    the grid rather than a misleading number."""
    out: dict[str, int] = {}
    for c in CATEGORIES:
        key = c["key"]
        if key == "workout":
            out[key] = _workout_scoring_sessions(maps.get("workouts", {}).get(uid, {}))
        elif key == "steps":
            out[key] = int(maps.get("steps", {}).get(uid, 0)) // 1000
        elif key == "goal_pace":
            out[key] = 1 if (maps.get("goal_pace", {}).get(uid, 0) > 0) else 0
        else:
            out[key] = len(maps.get(c["map_key"], {}).get(uid, set()))
    return out


def _points_by_cat(maps: dict, uid: str) -> dict[str, int]:
    """Points earned in each category — used for the per-member comparison grid.
    Workouts get the tiered formula; goal pace is precomputed in the map
    (5 or 15 directly); everything else is count × per."""
    counts = _counts_by_cat(maps, uid)
    out: dict[str, int] = {}
    for c in CATEGORIES:
        key = c["key"]
        if key == "workout":
            out[key] = _workout_points_for(maps.get("workouts", {}).get(uid, {}))
        elif key == "goal_pace":
            out[key] = int(maps.get("goal_pace", {}).get(uid, 0))
        else:
            out[key] = counts[key] * c["per"]
    return out


def _score_from_maps(maps: dict, uid: str) -> int:
    return int(sum(_points_by_cat(maps, uid).values()))


def _breakdown_from_maps(maps: dict, uid: str) -> dict:
    """Per-category point breakdown for one user — same numbers that sum to the
    user's league score, so the 'How scoring works' panel always reconciles.
    Workouts + goal_pace bypass count×per math (tiered + status-based)."""
    counts = _counts_by_cat(maps, uid)
    pts    = _points_by_cat(maps, uid)
    items = []
    for c in CATEGORIES:
        key = c["key"]
        item = {**{k: c[k] for k in ("key", "label", "icon", "per", "per_unit")},
                "count": counts[key], "points": pts[key]}
        if "tier" in c:
            item["tier"] = c["tier"]
        items.append(item)
    return {"items": items, "total": sum(i["points"] for i in items)}


def _weekly_scores(sb, ids: list[str], start: str, end: str, today_iso: str = "") -> dict[str, int]:
    """Engagement points per user from `start`..`end` (inclusive). Works for
    everyone regardless of wearable; six batched reads now. `today_iso` is
    used for the goal-pace calc (defaults to `end` if not supplied)."""
    if not ids:
        return {}
    maps = _weekly_maps(sb, ids, start, end, today_iso=today_iso or end)
    return {uid: _score_from_maps(maps, uid) for uid in ids}


# ── Main entry point ──────────────────────────────────────────────────────────

def weekly_points(user_ids: list[str], today_str: str) -> dict[str, int]:
    """Engagement points for each user for the current Mon–Sun week.

    Public helper so other surfaces (e.g. the friend leaderboard) can rank by
    the same inclusive metric Leagues use.
    """
    if not user_ids:
        return {}
    today = date.fromisoformat(today_str)
    monday = today - timedelta(days=today.weekday())
    try:
        return _weekly_scores(_sb(), list(user_ids), monday.isoformat(), today_str, today_iso=today_str)
    except Exception:
        return {}


def latest_healthspan_rows(sb, ids: list[str], week_start: str) -> dict[str, dict]:
    """Latest weekly_healthspan_history row per user this week:
    {uid: {"score": int, "components": {...}}}."""
    out: dict[str, dict] = {}
    try:
        res = (sb.table("weekly_healthspan_history")
                 .select("user_id, date, score, components")
                 .in_("user_id", ids)
                 .gte("date", week_start)
                 .order("date", desc=True)
                 .execute())
        for r in (res.data or []):
            uid = r.get("user_id")
            if uid and uid not in out and r.get("score") is not None:
                out[uid] = {"score": int(r["score"]), "components": r.get("components") or {}}
    except Exception:
        pass
    return out


def ensure_components(sb, rows: dict[str, dict], ids: list[str], today_iso: str) -> dict[str, dict]:
    """Members whose latest snapshot has no band breakdown (rows written
    before 2026-10-16, or users who haven't opened the app since) get
    one computed live and persisted, so the League can be fair and
    show the math today rather than after the next cron."""
    import healthspan as hspan
    import oura_cache as oc
    import threading, time as _time
    missing = [uid for uid in ids if not (rows.get(uid) or {}).get("components")]
    # Only compute inline for members who have a snapshot but no breakdown
    # (cheap, bounded); members with NO snapshot at all are handled in the
    # background so the board never waits on data-less friends.
    inline = [uid for uid in missing if rows.get(uid)][:3]
    background = [uid for uid in missing if uid not in inline
                  and _time.time() - _ENSURE_TRIED.get(uid, 0) >= 6 * 3600]
    for uid in background:
        _ENSURE_TRIED[uid] = _time.time()

    def _compute(uid: str, persist: bool = True):
        try:
            _rm, _slm, am, smm = oc.get_days(uid, days=8)
            snap = hspan.compute(uid, today_iso, am or {}, smm or {}, {})
            if snap.get("score") is None:
                return None
            if persist:
                hspan.persist_and_delta(uid, today_iso, snap)
            return {"score": int(snap["score"]), "components": snap.get("components") or {}}
        except Exception:
            log.exception("ensure_components failed for %s", uid)
            return None

    for uid in inline:
        r = _compute(uid)
        if r:
            rows[uid] = r
    if background:
        threading.Thread(target=lambda: [_compute(u) for u in background], daemon=True).start()
    return rows


_ENSURE_TRIED: dict[str, float] = {}


# ── Net League: golf-style handicap (David 2026-10-17) ──────────────
#
# "Me and 3 friends want to compete but one is fit, one is very
# overweight, one is much younger and one is much older." Absolute
# scores mean the same guy buys coffee every week and quits. Golf solved
# this: play against PAR, and give everyone their own par.
#
#   par      = average of the BEST 40% of your daily Health Span scores
#              in the 28 days before this week's Monday (best 8 of 20 in
#              golf). Dropping the bad days means you can't sandbag a
#              lazy baseline into strokes.
#   scratch  = par is capped at SCRATCH_PAR (90). The score tops out at
#              100, so a fit player's best days average ~99 and he could
#              never beat par. Above 90 the game is holding it.
#   slow up  = par can fall at most 3 points vs last week's par (golf's
#              soft cap): a bad month can't quietly hand you strokes.
#   net      = this week's score − par. The League ranks on net.
#   provisional = fewer than 10 scored days in the window; shown as "≈".
#
# Gross (the Health Span score itself) stays what the doctor cares about.
# Net is the game.

PAR_WINDOW_DAYS = 28
PAR_BEST_FRACTION = 0.4
PAR_MIN_DAYS_FULL = 10
PAR_MIN_DAYS_ANY = 3
SCRATCH_PAR = 90
PAR_MAX_DROP_PER_WEEK = 3


PAR_BEST_OF_MIN_DAYS = 20   # below this, use the median (honeymoon guard)


def _par_from_scores(scores: list[int]) -> Optional[int]:
    """Best-40% once a real month exists. While history is short (a new
    player, or one who just started logging), the best 40% of ten days
    IS the honeymoon week and would set a par they then fail against —
    so use the median until there are 20 scored days."""
    if len(scores) < PAR_MIN_DAYS_ANY:
        return None
    s = sorted(scores, reverse=True)
    if len(s) < PAR_BEST_OF_MIN_DAYS:
        mid = len(s) // 2
        med = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
        return min(SCRATCH_PAR, int(round(med)))
    k = max(PAR_MIN_DAYS_ANY, int(round(len(s) * PAR_BEST_FRACTION)))
    best = s[:k]
    return min(SCRATCH_PAR, int(round(sum(best) / len(best))))


def _league_holds(sb, ids: list[str], today_iso: str) -> dict[str, bool]:
    """Medical hold (golf has one too): user_profiles.league_hold_until
    >= today → sits out the League this week, no coffee owed."""
    out = {uid: False for uid in ids}
    if not sb or not ids:
        return out
    try:
        res = (sb.table("user_profiles").select("user_id, league_hold_until")
                 .in_("user_id", ids).execute())
        for r in (res.data or []):
            hu = r.get("league_hold_until")
            if hu and str(hu)[:10] >= today_iso[:10]:
                out[r["user_id"]] = True
    except Exception:
        pass
    return out


_BACKFILL_TRIED: dict[str, float] = {}


def _backfill_thin_history(sb, ids: list[str], week_start: str) -> None:
    """New-member par (2026-10-17): if a member has fewer than
    PAR_MIN_DAYS_FULL scored days in the par window, compute the missing
    days from the device history they connected with. Once per user per
    6h so a member whose watch truly has no data doesn't cost a backfill
    on every League load."""
    import time as _time
    import healthspan as hspan
    try:
        monday = date.fromisoformat(week_start)
    except Exception:
        return
    lo = (monday - timedelta(days=PAR_WINDOW_DAYS)).isoformat()
    hi = (monday - timedelta(days=1)).isoformat()
    try:
        res = (sb.table("weekly_healthspan_history").select("user_id")
                 .in_("user_id", ids).gte("date", lo).lte("date", hi).execute())
        counts: dict[str, int] = {}
        for r in (res.data or []):
            counts[r["user_id"]] = counts.get(r["user_id"], 0) + 1
    except Exception:
        return
    now = _time.time()
    import threading
    todo = [uid for uid in ids if counts.get(uid, 0) < PAR_MIN_DAYS_FULL
            and now - _BACKFILL_TRIED.get(uid, 0) >= 6 * 3600]
    for uid in todo:
        _BACKFILL_TRIED[uid] = now

    # Off the request path (David 2026-10-27: the Clubhouse took ~30s
    # because four data-less friends were being backfilled inline).
    def _run(uids: list[str]):
        for uid in uids:
            try:
                n = hspan.backfill_history(uid, days=PAR_WINDOW_DAYS + 7)
                log.info("league par backfill: %s wrote %d day(s)", uid[:12], n)
            except Exception:
                log.exception("league par backfill failed for %s", uid)
    if todo:
        threading.Thread(target=_run, args=(todo,), daemon=True).start()


def compute_par(sb, ids: list[str], week_start: str) -> dict[str, dict]:
    """{uid: {"par": int|None, "provisional": bool, "days": n}} for the
    week starting `week_start` (Monday). Window = the 28 days before it."""
    out: dict[str, dict] = {uid: {"par": None, "provisional": True, "days": 0} for uid in ids}
    if not sb or not ids:
        return out
    _backfill_thin_history(sb, ids, week_start)
    try:
        monday = date.fromisoformat(week_start)
    except Exception:
        return out
    lo = (monday - timedelta(days=PAR_WINDOW_DAYS + 7)).isoformat()  # +7 so last week's par is computable
    hi = (monday - timedelta(days=1)).isoformat()
    try:
        res = (sb.table("weekly_healthspan_history")
                 .select("user_id, date, score")
                 .in_("user_id", ids)
                 .gte("date", lo).lte("date", hi)
                 .execute())
        rows = res.data or []
    except Exception:
        return out
    by_uid: dict[str, list[tuple[str, int]]] = {}
    for r in rows:
        if r.get("score") is None:
            continue
        by_uid.setdefault(r["user_id"], []).append((str(r["date"])[:10], int(r["score"])))
    this_lo = (monday - timedelta(days=PAR_WINDOW_DAYS)).isoformat()
    prev_lo = (monday - timedelta(days=PAR_WINDOW_DAYS + 7)).isoformat()
    prev_hi = (monday - timedelta(days=8)).isoformat()
    for uid in ids:
        pts = by_uid.get(uid, [])
        cur = [s for d, s in pts if this_lo <= d <= hi]
        par = _par_from_scores(cur)
        if par is None:
            continue
        prev = _par_from_scores([s for d, s in pts if prev_lo <= d <= prev_hi])
        if prev is not None and par < prev - PAR_MAX_DROP_PER_WEEK:
            par = prev - PAR_MAX_DROP_PER_WEEK
        out[uid] = {"par": par, "provisional": len(cur) < PAR_MIN_DAYS_FULL, "days": len(cur)}
    return out


def net_of(score: Optional[int], par_info: Optional[dict]) -> Optional[int]:
    if score is None or not par_info or par_info.get("par") is None:
        return None
    return int(score) - int(par_info["par"])


def fair_scores(rows: dict[str, dict]) -> tuple[dict[str, Optional[int]], list[str]]:
    """Score every player on the bands EVERY scored player has (David
    2026-10-16: the sleep-timing band only exists for Oura users, so an
    Apple Watch user was scored out of 40 and David out of 50 — and he
    lost 9 of his 12-point gap on a band Chris wasn't even scored on).

    Returns ({uid: fair_score_or_None}, common_band_keys). When no
    components are stored yet (pre-migration rows) falls back to the
    stored score so the League never goes blank."""
    comp = {uid: (r.get("components") or {}) for uid, r in rows.items()}
    with_bands = {uid: c for uid, c in comp.items() if c}
    if len(with_bands) < 2:
        return {uid: r.get("score") for uid, r in rows.items()}, []
    common = set.intersection(*(set(c.keys()) for c in with_bands.values()))
    if len(common) < 2:
        # Too little overlap to compare fairly — fall back to stored scores.
        return {uid: r.get("score") for uid, r in rows.items()}, []
    out: dict[str, Optional[int]] = {}
    for uid, r in rows.items():
        c = comp.get(uid) or {}
        if not c:
            out[uid] = r.get("score")
            continue
        pts = sum(float((c[k] or {}).get("points") or 0) for k in common)
        mx  = sum(float((c[k] or {}).get("max") or 0) for k in common)
        out[uid] = int(round(100 * pts / mx)) if mx > 0 else r.get("score")
    return out, sorted(common)


# ── League groups (2026-12-10) ─────────────────────────────────────────────
# Until now there was ONE league: everyone who opened the app landed on
# David's card. That cannot survive a second group of friends, so a league
# is now a group (`league_groups`) and `leagues.tier` carries the group id
# for the weekly rows. League 1 is the founding league. The roster's source
# of truth is league_group_members; the weekly `league_members` rows are
# synced from it.
#
# A player can be in SEVERAL leagues (David, same day: "I do not like only
# one league per player") — the family card and the friends card are
# different fields. Strokes are scored against your own usual, so a player's
# net is the same on every card; only the company differs.

FOUNDING_LEAGUE = 1
MAX_LEAGUES_PER_PLAYER = 8


def leagues_of(sb, user_id: str) -> list[int]:
    """Every league this player is in, oldest membership first."""
    try:
        res = sb.table("league_group_members").select("league_group_id, joined_at").eq("user_id", user_id).execute()
        rows = sorted((res.data or []), key=lambda r: str(r.get("joined_at") or ""))
        out: list[int] = []
        for r in rows:
            g = int(r["league_group_id"])
            if g not in out:
                out.append(g)
        return out
    except Exception as exc:
        log.warning("leagues_of failed for %s: %r", user_id[:10], exc)
        return []


def group_member_ids(sb, gid: int) -> list[str]:
    try:
        res = sb.table("league_group_members").select("user_id").eq("league_group_id", gid).execute()
        return sorted({r["user_id"] for r in (res.data or []) if r.get("user_id")})
    except Exception as exc:
        log.warning("group_member_ids failed for league %s: %r", gid, exc)
        return []


def is_member(sb, user_id: str, gid: int) -> bool:
    return gid in leagues_of(sb, user_id)


def default_league(sb, user_id: str) -> Optional[int]:
    """The card a player sees first: their biggest league, oldest on a tie."""
    mine = leagues_of(sb, user_id)
    if not mine:
        return None
    if len(mine) == 1:
        return mine[0]
    sizes = {g: len(group_member_ids(sb, g)) for g in mine}
    return sorted(mine, key=lambda g: (-sizes[g], mine.index(g)))[0]


def league_of(sb, user_id: str) -> Optional[int]:
    """Back-compat name for the player's default league."""
    return default_league(sb, user_id)


def group_info(sb, gid: int) -> dict:
    try:
        res = sb.table("league_groups").select("id, name, owner_user_id, auto_created").eq("id", gid).limit(1).execute()
        if res.data:
            return res.data[0]
    except Exception as exc:
        log.warning("group_info failed for league %s: %r", gid, exc)
    return {"id": gid, "name": "Your League", "owner_user_id": None}


def league_cards(sb, user_id: str) -> list[dict]:
    """The player's leagues for the switcher: id, name, owner flag, size."""
    out = []
    for g in leagues_of(sb, user_id):
        info = group_info(sb, g)
        out.append({"id": g, "name": info.get("name") or "Your League",
                    "is_owner": info.get("owner_user_id") == user_id,
                    "member_count": len(group_member_ids(sb, g))})
    return out


def active_group_ids(sb, min_members: int = 2) -> list[int]:
    """League groups with at least `min_members` players — the ones the
    20-minute loop keeps standings for. Founding league first."""
    try:
        res = sb.table("league_group_members").select("league_group_id").execute()
    except Exception as exc:
        log.warning("active_group_ids failed: %r", exc)
        return [FOUNDING_LEAGUE]
    counts: dict[int, int] = {}
    for r in (res.data or []):
        g = int(r["league_group_id"])
        counts[g] = counts.get(g, 0) + 1
    out = sorted(g for g, n in counts.items() if n >= min_members)
    if FOUNDING_LEAGUE in out:
        out.remove(FOUNDING_LEAGUE)
        out.insert(0, FOUNDING_LEAGUE)
    return out


def _first_name(sb, user_id: str) -> str:
    try:
        nm = (_names_for(sb, [user_id]).get(user_id) or "").strip()
    except Exception:
        nm = ""
    nm = nm.split(" ")[0] if nm else ""
    return nm if nm and nm.lower() not in {"friend", "backnine"} else ""


def add_member(sb, user_id: str, gid: int) -> None:
    """Idempotent. No upsert: the table's unique key changed shape between
    deploys (user_id alone → user_id + league), and a plain check-then-insert
    is right under both."""
    ex = (sb.table("league_group_members").select("user_id").eq("user_id", user_id)
            .eq("league_group_id", gid).limit(1).execute())
    if ex.data:
        return
    sb.table("league_group_members").insert({"user_id": user_id, "league_group_id": gid}).execute()
    log.info("league join: %s → league %s", user_id[:10], gid)


def create_group(sb, owner_id: str, name: Optional[str] = None, auto: bool = False) -> int:
    """A new league with `owner_id` as organizer and first player. `auto` marks
    the league every invite-less newcomer is given, so it can be cleaned up
    if they turn out to have been invited after all."""
    clean = " ".join(str(name or "").split())[:40]
    if len(clean) < 2:
        first = _first_name(sb, owner_id)
        clean = f"{first}'s League" if first else "My League"
    ins = sb.table("league_groups").insert({"name": clean, "owner_user_id": owner_id, "auto_created": bool(auto)}).execute()
    gid = int(ins.data[0]["id"])
    add_member(sb, owner_id, gid)
    log.info("league created: %s (%s) by %s auto=%s", gid, clean, owner_id[:10], auto)
    return gid


def _drop_from_current_week(sb, gid: int, user_id: str) -> None:
    """Take a player off this week's card of a league they have left."""
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime as _dt
        t = _dt.now(tz=ZoneInfo("America/Los_Angeles")).date()
        monday = (t - timedelta(days=t.weekday())).isoformat()
        wk = sb.table("leagues").select("id").eq("tier", gid).eq("week_start", monday).limit(1).execute()
        if wk.data:
            sb.table("league_members").delete().eq("league_id", wk.data[0]["id"]).eq("user_id", user_id).execute()
    except Exception as exc:
        log.warning("drop from current week failed (%s, league %s): %r", user_id[:10], gid, exc)


def leave_group(sb, user_id: str, gid: int) -> None:
    sb.table("league_group_members").delete().eq("user_id", user_id).eq("league_group_id", gid).execute()
    _drop_from_current_week(sb, gid, user_id)
    log.info("league leave: %s left league %s", user_id[:10], gid)


def join_group(sb, user_id: str, gid: int) -> int:
    """Add a player to league `gid`. Their other leagues are untouched."""
    add_member(sb, user_id, gid)
    return gid


def _inviter_league(sb, user_id: str) -> Optional[int]:
    """The league of whoever brought this player in: the friend who
    initiated the friendship first, else any friend who has a league."""
    try:
        a = sb.table("friendships").select("user_id_a, user_id_b, initiated_by, created_at").eq("user_id_a", user_id).is_("deleted_at", "null").execute()
        b = sb.table("friendships").select("user_id_a, user_id_b, initiated_by, created_at").eq("user_id_b", user_id).is_("deleted_at", "null").execute()
    except Exception:
        return None
    rows = sorted((a.data or []) + (b.data or []), key=lambda r: str(r.get("created_at") or ""))
    cands: list[str] = []
    for r in rows:   # inviters first, oldest friendship first
        other = r["user_id_b"] if r["user_id_a"] == user_id else r["user_id_a"]
        if r.get("initiated_by") == other:
            cands.append(other)
    for r in rows:
        other = r["user_id_b"] if r["user_id_a"] == user_id else r["user_id_a"]
        if other not in cands:
            cands.append(other)
    for other in cands:
        g = default_league(sb, other)
        if g is not None and len(group_member_ids(sb, g)) >= 2:
            return g
    for other in cands:
        g = default_league(sb, other)
        if g is not None:
            return g
    return None


def ensure_league(sb, user_id: str) -> int:
    """Every player has at least one league. None yet: join the league of the
    friend who invited you; no such friend: you start your own. Raises if a
    league can be neither found nor made — callers show an empty card; a
    stranger is never dropped onto someone else's."""
    gid = default_league(sb, user_id)
    if gid is not None:
        return gid
    inv = _inviter_league(sb, user_id)
    if inv is not None:
        return join_group(sb, user_id, inv)
    return create_group(sb, user_id, auto=True)


def _discard_auto_solo_leagues(sb, user_id: str, keep: int) -> None:
    """A newcomer who opened the app before their invite was applied was
    given a league of one. Now that they are on a real card, remove it."""
    for g in leagues_of(sb, user_id):
        if g == keep or g == FOUNDING_LEAGUE:
            continue
        info = group_info(sb, g)
        if info.get("auto_created") and info.get("owner_user_id") == user_id and group_member_ids(sb, g) == [user_id]:
            try:
                leave_group(sb, user_id, g)
                sb.table("league_groups").delete().eq("id", g).execute()
            except Exception as exc:
                log.warning("discard solo league %s failed: %r", g, exc)


def join_inviters_league(sb, inviter_id: str, accepter_id: str, gid: Optional[int] = None) -> Optional[int]:
    """An invite link is an invitation to a league: the one named in the link
    (`gid`) when the inviter really is in it, else the inviter's main league.
    The accepter keeps any other leagues they play in."""
    try:
        target = gid if (gid is not None and is_member(sb, inviter_id, gid)) else ensure_league(sb, inviter_id)
        if len(leagues_of(sb, accepter_id)) >= MAX_LEAGUES_PER_PLAYER and not is_member(sb, accepter_id, target):
            return None
        join_group(sb, accepter_id, target)
        _discard_auto_solo_leagues(sb, accepter_id, keep=target)
        return target
    except Exception as exc:
        log.warning("join_inviters_league failed (%s → %s): %r", accepter_id[:10], inviter_id[:10], exc)
        return None


def sync_week_roster(sb, gid: int, week_league_id: str) -> list[str]:
    """Make this week's `league_members` rows match the league group."""
    ids = group_member_ids(sb, gid)
    try:
        cur = sb.table("league_members").select("user_id").eq("league_id", week_league_id).execute()
        have = {r["user_id"] for r in (cur.data or [])}
    except Exception:
        have = set()
    for uid in ids:
        if uid not in have:
            _ensure_member(sb, week_league_id, uid)
    return ids


_CARRIED: dict[str, float] = {}   # league_id -> epoch of last carry-forward


def _carry_forward_members(sb, tier: int, league_id: str, monday: date) -> None:
    """Enrol last week's members in this week's league.

    Membership used to be created only when a player opened the app, so a
    player who didn't open BackNine between Monday and the Sunday text
    simply vanished from the board (Josh, week of 2026-10-26). The server
    owns the clock: once you've played a week you're in every week until
    you leave. Throttled to once per 30 min per league per process.
    """
    import time
    now = time.time()
    if now - _CARRIED.get(league_id, 0) < 1800:
        return
    _CARRIED[league_id] = now
    try:
        prev_start = (monday - timedelta(days=7)).isoformat()
        prev = sb.table("leagues").select("id").eq("tier", tier).eq("week_start", prev_start).execute()
        if not prev.data:
            return
        prev_id = prev.data[0]["id"]
        prev_members = sb.table("league_members").select("user_id").eq("league_id", prev_id).execute()
        cur_members  = sb.table("league_members").select("user_id").eq("league_id", league_id).execute()
        have = {r["user_id"] for r in (cur_members.data or [])}
        for r in (prev_members.data or []):
            uid = r.get("user_id")
            if uid and uid not in have:
                _ensure_member(sb, league_id, uid)
    except Exception:
        pass


def get_current_league(user_id: str, today_str: str, tier: Optional[int] = None) -> dict:
    """Fetch the user's league for the current week and return live standings.
    `tier` is the league group id (2026-12-10); None = the player's own league."""
    sb = _sb()
    # A requested league must be one the player is in; otherwise their main card.
    # One read in the usual case of a single league (speed is a feature).
    mine = leagues_of(sb, user_id)
    if tier is None or tier not in mine:
        tier = mine[0] if len(mine) == 1 else ensure_league(sb, user_id)
    today = date.fromisoformat(today_str)
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    week_start, week_end = monday.isoformat(), sunday.isoformat()

    league = _get_or_create_league(sb, tier, week_start, week_end)
    league_id = league.get("id")
    if not league_id:
        return {"league": None, "standings": [], "me_rank": None, "days_left": None, "member_count": 0, "my_breakdown": None, "categories": CATEGORY_META}

    # The roster is the league group; this week's rows are synced from it.
    ids = sync_week_roster(sb, tier, league_id)
    if user_id not in ids:
        ids.append(user_id)
        _ensure_member(sb, league_id, user_id)
    ginfo = group_info(sb, tier)

    maps = _weekly_maps(sb, ids, week_start, today_str, today_iso=today_str)
    scores = {uid: _score_from_maps(maps, uid) for uid in ids}
    my_breakdown = _breakdown_from_maps(maps, user_id)
    names = _names_for(sb, ids)

    # Weekly Health Span Score per member (David 2026-08-11 — leaderboard
    # now ranks by the same behavior score users see on their own
    # Scorecard, replacing opaque engagement points as the primary
    # metric). Read the latest snapshot from weekly_healthspan_history
    # within this league week; members who haven't opened the app this
    # week have no snapshot → healthspan None → rank at the bottom.
    healthspan: dict[str, Optional[int]] = {uid: None for uid in ids}
    hs_rows = ensure_components(sb, latest_healthspan_rows(sb, ids, week_start), ids, today_str)
    fair, common_bands = fair_scores(hs_rows)
    # Net League (2026-10-17): the ranking metric is net-of-par on the
    # full Health Span score. Par is self-relative, so band fairness is
    # mostly solved by construction; `fair` stays for the math view.
    pars = compute_par(sb, ids, week_start)
    holds = _league_holds(sb, ids, today_str)
    # Strokes gained (2026-11-20): the League ranks on each band against the
    # player's own usual, not on Health Span net of par — see strokes.py.
    import strokes as _sg
    sg = _sg.for_users(ids, monday, today, live=True)
    for uid in ids:
        healthspan[uid] = (hs_rows.get(uid) or {}).get("score")
    # Refresh cached scores (best-effort) so other surfaces can read them cheaply.
    for uid in ids:
        try:
            sb.table("league_members").update({"weekly_score": scores.get(uid, 0)}) \
                .eq("league_id", league_id).eq("user_id", uid).execute()
        except Exception:
            pass

    standings = [
        {
            "user_id": uid,
            "name":    names.get(uid, "Friend"),
            "score":   scores.get(uid, 0),
            # Primary ranking metric (David 2026-08-11): the member's
            # Weekly Health Span Score. None = no snapshot this week.
            "healthspan": healthspan.get(uid),
            # Net League (2026-10-17): par + net; rank on net.
            "par":            (pars.get(uid) or {}).get("par"),
            "par_provisional": bool((pars.get(uid) or {}).get("provisional", True)),
            "par_days":       (pars.get(uid) or {}).get("days", 0),
            "net":            None if holds.get(uid) else (sg.get(uid) or {}).get("net"),
            "net_exact":      None if holds.get(uid) else (sg.get(uid) or {}).get("net_exact"),
            "strokes":        (sg.get(uid) or {}).get("bands") or {},
            "strokes_provisional": bool((sg.get(uid) or {}).get("provisional", True)),
            "on_hold":        bool(holds.get(uid)),
            # Show the math (David 2026-10-16): each player's bands with
            # points earned / possible, plus the fair (shared-band) score.
            "bands":      (hs_rows.get(uid) or {}).get("components") or {},
            "fair_score": fair.get(uid),
            "full_score": (hs_rows.get(uid) or {}).get("score"),
            "is_me":   uid == user_id,
            # `level` retained as null for client backwards-compat — the
            # badge/XP/Level layer was removed.
            "level":   None,
            "points_by_cat": _points_by_cat(maps, uid),
        }
        for uid in ids
    ]
    # Rank: Health Span first (None sorts last), engagement points as
    # tiebreaker, then name for stability.
    # Rank: net-of-par first (None/on-hold last), gross as tiebreaker,
    # engagement points, then name.
    standings.sort(key=lambda s: (
        -(s["net_exact"] if s.get("net_exact") is not None else -10_000),
        -(s["healthspan"] if s["healthspan"] is not None else -1),
        -s["score"],
        s["name"].lower(),
    ))
    for i, s in enumerate(standings):
        s["rank"] = i + 1

    me_rank = next((s["rank"] for s in standings if s["is_me"]), None)
    days_left = max(0, (sunday - today).days)

    return {
        "league": {
            "tier":       tier,
            "tier_name":  TIER_NAMES.get(tier, "Bronze"),
            "week_start": week_start,
            "week_end":   week_end,
            "id":         tier,
            "name":       ginfo.get("name") or "Your League",
            "is_owner":   ginfo.get("owner_user_id") == user_id,
        },
        # Every league this player is in, for the switcher (2026-12-10).
        "leagues":      ([{"id": tier, "name": ginfo.get("name") or "Your League",
                           "is_owner": ginfo.get("owner_user_id") == user_id, "member_count": len(standings)}]
                         if len(mine) <= 1 else league_cards(sb, user_id)),
        "standings":    standings,
        "me_rank":      me_rank,
        "days_left":    days_left,
        "member_count": len(standings),
        "my_breakdown": my_breakdown,
        "categories":   CATEGORY_META,
        # Band keys every scored player shares — the League is scored on
        # these only. Empty = stored scores used (no overlap data yet).
        "common_bands": common_bands,
        "scoring": {
            "mode": "strokes",
            "par_rule": _sg.RULE_TEXT,
            "scratch_par": SCRATCH_PAR,
        },
    }
