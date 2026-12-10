"use client";

/**
 * WeeklyLeague — global weekly engagement-point leaderboard, shown in the
 * Clubhouse. Was originally framed as a Duolingo-style tier system
 * (Bronze/Silver/Gold/…) but the promotion mechanic was never implemented,
 * so we dropped the tier metaphor and use the universal "Weekly Leaderboard"
 * label. Real competition lives in the friend matchups + engagement points.
 *
 * Everyone is auto-grouped into a league for the Mon–Sun week and ranked by
 * engagement points (daily check-in, logging workouts/meals/weigh-ins, plus a
 * step bonus for tracker users). Pulls /api/leagues/current on mount (which
 * also joins the user into the week's league). Gives even a friendless user
 * with no wearable a live, refreshing race — the community cold-start fix.
 */

import { useEffect, useState } from "react";
import StrokesMath, { fmtStrokes } from "@/components/StrokesMath";
import { LeagueInviteSheet, ShareCardButton } from "@/components/LeagueShare";
import { api, type LeagueResponse, type LeagueBreakdownItem, type LeagueCategory, type WeekPace, type FinalCard } from "@/lib/api";

interface Props {
  /** Open the share/invite sheet — surfaced when the league is sparse. */
  onInvite?: () => void;
  /** When set, renders a "See full Clubhouse →" link in the header so this
   *  card on the Scorecard surface always has a clear path back to the
   *  rest of the social hub (Pulse, groups, challenges). No link rendered
   *  when undefined (Clubhouse placement, where the card already IS the
   *  destination). */
  onSeeMore?: () => void;
}

const MEDAL = ["🥇", "🥈", "🥉"];

/** Compact column labels for the per-task grid header / legend chips. */
const SHORT: Record<string, string> = {
  checkin: "Check-in", workout: "Workout", meal: "Meal", weighin: "Weigh-in",
  goal_pace: "Goal pace", steps: "Steps",
};

/** Shown when the backend hasn't returned a personal breakdown (older API or
 * soft-fail). Same point values as backend/leagues.py — keep in sync. */
const FALLBACK_RULES: LeagueBreakdownItem[] = [
  { key: "checkin",   label: "Daily check-in", icon: "✅", per: 10, per_unit: "day",       count: 0, points: 0 },
  { key: "workout",   label: "Workouts",       icon: "💪", per: 20, per_unit: "first/day", count: 0, points: 0,
    tier: { extra_per: 5, max_per_day: 3 } },
  { key: "meal",      label: "Log a meal",     icon: "🍳", per: 5,  per_unit: "day",       count: 0, points: 0 },
  { key: "weighin",   label: "Log a weigh-in", icon: "⚖️", per: 5,  per_unit: "day",       count: 0, points: 0 },
  { key: "goal_pace", label: "Goal pace",      icon: "🎯", per: 15, per_unit: "week",      count: 0, points: 0,
    tier: { behind_pts: 5 } },
  { key: "steps",     label: "Steps (Oura)",   icon: "👟", per: 1,  per_unit: "1k steps",  count: 0, points: 0 },
];

/** Render the points rule for a category as compact text for the pill row.
 *  Handles both tiered shapes:
 *    - workouts: `{ extra_per, max_per_day }` (additional points per repeat action)
 *    - goal pace: `{ behind_pts }` (alternate value for the behind-pace bucket)
 */
function ruleLabel(c: { key?: string; per: number; per_unit: string; tier?: { extra_per?: number; max_per_day?: number; behind_pts?: number } }): string {
  if (c.tier?.behind_pts != null) {
    return `+${c.per} on pace · +${c.tier.behind_pts} behind`;
  }
  if (c.tier?.extra_per != null && c.tier?.max_per_day != null) {
    return `+${c.per} 1st · +${c.tier.extra_per} each more (max ${c.tier.max_per_day}/day)`;
  }
  if (c.per_unit === "1k steps") return `+${c.per}/1k`;
  return `+${c.per}/${c.per_unit}`;
}

/** Pick the single highest-value daily habit the user hasn't earned yet this
 * week — the "quickest win" to climb the standings. Steps are excluded (they're
 * a tracker-only volume bonus, not a tap-to-earn action). */
function quickestWin(items: LeagueBreakdownItem[]): LeagueBreakdownItem | null {
  const untapped = items.filter(i => i.key !== "steps" && i.count === 0);
  if (!untapped.length) return null;
  return untapped.reduce((best, i) => (i.per > best.per ? i : best));
}

export default function WeeklyLeague({ onInvite, onSeeMore }: Props) {
  const [data, setData] = useState<LeagueResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [showScoring, setShowScoring] = useState(false);
  // Show-your-math (David 2026-10-16): tap a player to see the bands
  // behind their score, and which bands the League is judged on.
  const [openUid, setOpenUid] = useState<string | null>(null);
  // Week pace (David 2026-10-30): the week as a bank account, not seven
  // pass/fail days. Fetched when opened — it walks the week's raw data.
  // The Friday text links backnine.health/league?from=friday → open this
  // section straight away so the tap lands on the thing the text promised.
  // Final card (David 2026-10-31): the week closes Monday morning, so the
  // Monday text links /league?w=<last Monday>. When `w` names a finished
  // week we show that week's frozen card on top, not the fresh empty one.
  const [finalCard, setFinalCard] = useState<FinalCard | null>(null);
  const [showFinal, setShowFinal] = useState(true);
  // Invite sheet (2026-12-10): link + ready-made message, always one tap away.
  const [showInvite, setShowInvite] = useState(false);
  // Which league's card is showing (2026-12-10: a player can be in several).
  // Remembered on this device; null = the server's pick (your biggest league).
  const [leagueId, setLeagueId] = useState<number | null>(() => {
    try { const v = Number(localStorage.getItem("bn_league") || ""); return v > 0 ? v : null; } catch { return null; }
  });
  const pickLeague = (id: number) => {
    try { localStorage.setItem("bn_league", String(id)); } catch { /* noop */ }
    setLoading(true);
    setLeagueId(id);
  };
  useEffect(() => {
    let w = "";
    try { w = new URLSearchParams(window.location.search).get("w") || ""; } catch { /* noop */ }
    if (!w) return;
    // Only a week that has already ended can have a final card.
    const monday = new Date(w + "T12:00:00");
    const sunday = new Date(monday.getTime() + 6 * 86400_000);
    if (isNaN(monday.getTime()) || sunday.getTime() > Date.now()) return;
    api.friends.finalCard(w, leagueId).then(fc => setFinalCard(fc?.standings ? fc : null)).catch(() => { /* soft */ });
  }, [leagueId]);
  const [showPace, setShowPace] = useState<boolean>(() => {
    try { return typeof window !== "undefined" && new URLSearchParams(window.location.search).get("from") === "friday"; }
    catch { return false; }
  });
  const [pace, setPace] = useState<WeekPace | null>(null);
  const [paceLoading, setPaceLoading] = useState(false);
  useEffect(() => {
    if (!showPace || pace || paceLoading) return;
    setPaceLoading(true);
    api.friends.pace()
      .then(setPace)
      .catch(() => { /* soft-fail */ })
      .finally(() => setPaceLoading(false));
  }, [showPace, pace, paceLoading]);

  useEffect(() => {
    // Refetch on foreground, not just mount (David 2026-09-11): the iOS
    // webview keeps this component alive for days, so a mount-only fetch
    // froze standings at whatever the server said at open time. Worse,
    // Health Span snapshots are upserted intraday — an early-morning
    // load (before Oura sleep syncs) can persist a partial score (64)
    // that later becomes 95; the Health Span card refreshes with the
    // dashboard, this card didn't, and the same screen showed both.
    // Now: refetch whenever the app returns to the foreground, throttled
    // to once a minute.
    let cancelled = false;
    let lastFetch = 0;
    const load = () => {
      lastFetch = Date.now();
      api.friends.league(leagueId)
        .then(res => { if (!cancelled) setData(res); })
        .catch(() => { /* soft-fail */ })
        .finally(() => { if (!cancelled) setLoading(false); });
    };
    load();
    const onWake = () => {
      if (document.visibilityState === "visible" && Date.now() - lastFetch > 60_000) load();
    };
    document.addEventListener("visibilitychange", onWake);
    window.addEventListener("focus", onWake);
    return () => {
      cancelled = true;
      document.removeEventListener("visibilitychange", onWake);
      window.removeEventListener("focus", onWake);
    };
  }, [leagueId]);

  if (loading) {
    return (
      <section className="rounded-2xl border border-gray-100 bg-white p-5 shadow-sm">
        <div className="h-4 w-1/3 bg-gray-100 rounded animate-pulse mb-3" />
        <div className="space-y-2">
          {[0, 1, 2].map(i => <div key={i} className="h-8 bg-gray-50 rounded animate-pulse" />)}
        </div>
      </section>
    );
  }

  if (!data || !data.league) return null;

  const { league, standings, me_rank, days_left, member_count, my_breakdown } = data;
  const soloOrTiny = member_count <= 1;
  const breakdown = my_breakdown ?? null;
  const win = breakdown ? quickestWin(breakdown.items) : null;

  // Column defs for the per-task grid (backend metadata, else local fallback).
  const cats: LeagueCategory[] =
    data.categories && data.categories.length
      ? data.categories
      : FALLBACK_RULES.map(({ key, label, icon, per, per_unit, tier }) => ({ key, label, icon, per, per_unit, tier }));
  // The grid needs per-member category points; show it once the backend supplies them.
  const hasGrid = standings.some(s => s.points_by_cat && Object.keys(s.points_by_cat).length > 0);

  return (
    <section className="rounded-2xl border border-gray-100 bg-white shadow-sm overflow-hidden">
      {showInvite && (
        <LeagueInviteSheet
          leagueId={league.id ?? null}
          onClose={() => setShowInvite(false)}
          onSwitch={id => { setShowInvite(false); pickLeague(id); }}
        />
      )}
      {finalCard?.standings && showFinal && (
        <FinalCardPanel card={finalCard} leagueName={data?.league?.name ?? "BackNine League"} onDismiss={() => setShowFinal(false)} />
      )}
      {/* Header */}
      <div
        className="px-5 py-3.5 flex items-center justify-between"
        style={{ background: "linear-gradient(135deg, #1B3829 0%, #2D6A4F 100%)" }}
      >
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-xl leading-none">🏆</span>
          <div className="min-w-0">
            {/* Tier metaphor (Bronze/Silver/Gold…) was dropped because the
                promotion mechanic was never built — see LeagueGlance.tsx. We
                ignore league.tier_name and render the universal "Weekly
                Leaderboard" header instead. */}
            <p className="text-white font-bold text-sm leading-tight truncate">{league.name || "Weekly Leaderboard"}</p>
            <p className="text-white/60 text-[10px] uppercase tracking-widest">
              {member_count} {member_count === 1 ? "player" : "players"} · this week
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {days_left != null && (
            <span className="text-[10px] text-white bg-white/15 backdrop-blur-sm rounded-full px-2.5 py-1 font-semibold">
              {days_left === 0 ? "Final day" : `${days_left}d left`}
            </span>
          )}
          <button
            onClick={() => setShowInvite(true)}
            className="text-[10px] text-[#1B3829] bg-white rounded-full px-2.5 py-1 font-bold hover:bg-white/90"
          >
            Invite
          </button>
          {onSeeMore && (
            <button
              onClick={onSeeMore}
              className="text-[10px] text-white/90 hover:text-white font-semibold underline-offset-2 hover:underline"
            >
              Clubhouse →
            </button>
          )}
        </div>
      </div>

      {/* League switcher — only when you play in more than one */}
      {(data.leagues?.length ?? 0) > 1 && (
        <div className="flex gap-1.5 overflow-x-auto px-4 py-2 border-b border-gray-100 bg-gray-50">
          {data.leagues!.map(l => (
            <button
              key={l.id}
              onClick={() => l.id !== league.id && pickLeague(l.id)}
              className={`shrink-0 rounded-full px-3 py-1 text-[11px] font-semibold border transition-colors ${
                l.id === league.id ? "bg-[#1B3829] text-white border-[#1B3829]" : "bg-white text-gray-700 border-gray-200 hover:border-[#1B3829]"
              }`}
            >
              {l.name}
            </button>
          ))}
        </div>
      )}

      {/* Standings */}
      <div className="divide-y divide-gray-50">
        {standings.slice(0, 12).map(s => {
          const top3 = s.rank <= 3;
          const bandKeys = Object.keys(s.strokes ?? {});
          const isOpen = openUid === s.user_id;
          return (
            <div key={s.user_id} className={s.is_me ? "bg-[#1B3829]/5" : ""}>
            <div
              role={bandKeys.length ? "button" : undefined}
              onClick={() => bandKeys.length && setOpenUid(isOpen ? null : s.user_id)}
              className={`flex items-center gap-3 px-4 py-2.5 ${bandKeys.length ? "cursor-pointer" : ""}`}
            >
              <span className={`w-7 text-center text-sm font-bold shrink-0 ${top3 ? "" : "text-gray-600"}`}>
                {top3 ? MEDAL[s.rank - 1] : s.rank}
              </span>
              <span className={`flex-1 text-sm truncate flex items-center gap-1.5 ${s.is_me ? "font-bold text-[#1B3829]" : "text-gray-700"}`}>
                <span className="truncate">{s.is_me ? "You" : s.name}</span>
                {/* Level chip removed — gamification layer was killed. */}
              </span>
              {/* Primary metric: Weekly Health Span Score (David
                  2026-08-11). Engagement points demoted to a small
                  secondary chip. Members without a snapshot this week
                  show an em-dash. */}
              {/* Net League (2026-10-17): headline is net-of-par, gross beside it. */}
              {s.on_hold ? (
                <span className="text-[11px] font-semibold text-gray-500 shrink-0">medical hold</span>
              ) : s.net != null ? (
                <span
                  className={`text-sm font-bold tabular-nums shrink-0 ${s.net > 0 ? "text-emerald-700" : s.net < 0 ? "text-red-600" : "text-gray-700"}`}
                  title="Strokes gained against your own usual — tap for the math"
                >
                  {s.net > 0 ? "+" : ""}{s.net}
                </span>
              ) : (
                <span className="text-sm font-semibold text-gray-400 shrink-0" title="No strokes yet — needs a week of history">
                  —
                </span>
              )}
              <span className="text-[11px] text-gray-600 shrink-0 tabular-nums">
                {s.healthspan != null ? `${s.healthspan} HS` : "— HS"}
              </span>
              <span
                className="text-[10px] text-gray-500 shrink-0 w-12 text-right"
                title="Weekly engagement points (secondary)"
              >
                {s.score.toLocaleString()} pts
              </span>
            </div>
            {isOpen && (
              <div className="px-4 pb-3 -mt-1">
                <StrokesMath strokes={s.strokes} net={s.on_hold ? null : s.net} rule={data?.scoring?.par_rule} />
              </div>
            )}
            </div>
          );
        })}
      </div>

      {/* Footer */}
      <div className="px-4 py-2.5 border-t border-gray-50 flex items-center justify-between gap-2">
        <p className="text-[11px] text-gray-600">
          {me_rank != null
            ? soloOrTiny
              ? "You're first in — invite friends to make it a race"
              : `You're #${me_rank} of ${member_count} · strokes gained against your own usual`
            : "Strokes gained — everyone plays against their own usual"}
          {" · tap a player for the math"}
        </p>
        {soloOrTiny ? (
          <button
            onClick={() => setShowInvite(true)}
            className="text-[11px] font-semibold text-[#1B3829] hover:underline shrink-0"
          >
            Invite →
          </button>
        ) : (
          <ShareCardButton
            className="text-[11px] font-semibold text-[#1B3829] hover:underline shrink-0 disabled:opacity-50"
            spec={{
              leagueName: league.name || "BackNine League",
              heading: "Standings",
              weekLabel: weekLabel(league.week_start),
              rows: standings.map(s => ({ name: s.name, net: s.net ?? null, on_hold: s.on_hold })),
            }}
          />
        )}
      </div>

      {/* Your week — pace chart, expandable */}
      <button
        onClick={() => setShowPace(v => !v)}
        className="w-full px-4 py-2.5 border-t border-gray-100 flex items-center justify-between text-left hover:bg-gray-50 transition-colors"
        aria-expanded={showPace}
      >
        <span className="text-xs font-semibold text-[#1B3829] flex items-center gap-1.5">
          <span>📈</span> Your week, stroke by stroke
        </span>
        <span className={`text-gray-600 text-xs transition-transform ${showPace ? "rotate-180" : ""}`}>⌄</span>
      </button>
      {showPace && (
        <div className="px-4 pb-4 pt-2 bg-gray-50/60 border-t border-gray-100">
          {paceLoading && !pace ? (
            <div className="h-24 bg-gray-100 rounded-xl animate-pulse" />
          ) : pace && pace.days.length ? (
            <WeekPaceChart pace={pace} />
          ) : (
            <p className="text-[11px] text-gray-500">Nothing scored this week yet.</p>
          )}
        </div>
      )}

      {/* How scoring works — expandable */}
      <button
        onClick={() => setShowScoring(v => !v)}
        className="w-full px-4 py-2.5 border-t border-gray-100 flex items-center justify-between text-left hover:bg-gray-50 transition-colors"
        aria-expanded={showScoring}
      >
        <span className="text-xs font-semibold text-[#1B3829] flex items-center gap-1.5">
          <span>📊</span> How scoring works
        </span>
        <span className={`text-gray-600 text-xs transition-transform ${showScoring ? "rotate-180" : ""}`}>⌄</span>
      </button>

      {showScoring && (
        <div className="px-4 pb-4 pt-1 bg-gray-50/60 border-t border-gray-100">
          {/* ── Primary: Health Span Score (updated for v2 sensor-only,
              David 2026-08-28 — the old explainer described engagement
              points as "how scoring works", which stopped being true
              when ranking moved to Health Span). ── */}
          {/* Strokes gained (David 2026-11-20: "the competition just comes
              down to sleep timing" — three of his four Health Span bands sat
              at the ceiling every day). The League now scores each band
              against your own usual, with no ceiling on movement. */}
          <p className="text-[11px] text-gray-600 mb-2 leading-relaxed">
            <span className="font-semibold text-gray-800">Strokes gained against your own usual.</span>{" "}
            Four things, each measured against your last eight weeks, all from your watch or ring. Beat your usual and you gain strokes; fall short and you give them back:
          </p>
          <div className="flex flex-wrap gap-1.5 mb-2">
            {[
              { icon: "👟", label: "Steps",       rule: "+1 per 5% over your usual day" },
              { icon: "🏃", label: "Activity",    rule: "+1 per 5% more active calories" },
              { icon: "😴", label: "Sleep hours", rule: "+1 per 15 min closer to 7–9 h" },
              { icon: "🕐", label: "Bedtime",     rule: "+1 per 10 min steadier" },
            ].map(b => (
              <span
                key={b.label}
                className="inline-flex items-center gap-1 rounded-full bg-white border border-gray-200 px-2 py-0.5 text-[10px]"
              >
                <span>{b.icon}</span>
                <span className="font-medium text-gray-700">{b.label}</span>
                <span className="font-semibold text-[#1B3829]">{b.rule}</span>
              </span>
            ))}
          </div>
          <p className="text-[10px] text-gray-500 mb-3 leading-relaxed">
            Each one is capped at ±6 for the week and builds day by day, so Tuesday&apos;s card is small and Sunday&apos;s is the whole round. Fewest strokes gained buys the coffee. Your Health Span score (HS) is still shown; it measures how healthy the week was, not who won it.
          </p>

          {/* Engagement-points tiebreaker section removed entirely
              (David 2026-08-31): the points machinery still breaks exact
              Health Span ties server-side, but explaining it here dragged
              the panel back into "log stuff for points" territory the
              sensor-only score was built to escape. */}
        </div>
      )}
    </section>
  );
}


/** The running card: cumulative net strokes after each day (line), the
 *  even line, the same-pace finish (dotted), and each band against your
 *  usual. Same numbers the standings rank on (backend/week_pace.py). */
function WeekPaceChart({ pace }: { pace: WeekPace }) {
  const W = 320, H = 110, padL = 8, padR = 34, padT = 10, padB = 18;
  const innerW = W - padL - padR, innerH = H - padT - padB;
  const played = pace.days.map((d, i) => ({ ...d, i })).filter(d => d.net != null);
  const vals = played.map(d => d.net as number).concat(pace.projected != null ? [pace.projected] : []).concat([0]);
  const span = Math.max(4, Math.ceil(Math.max(...vals.map(v => Math.abs(v))) + 1));
  const y = (v: number) => padT + innerH * (1 - (v + span) / (2 * span));
  const slot = innerW / 7;
  const x = (i: number) => padL + slot * i + slot / 2;
  const lastIdx = played.length ? played[played.length - 1].i : -1;
  const last = played.length ? (played[played.length - 1].net as number) : null;
  const linePts = played.map(d => `${x(d.i)},${y(d.net as number)}`).join(" ");
  const f = (v: number | null | undefined) => {
    if (v == null) return "—";
    const r = Math.round(v);
    return r === 0 ? "even" : `${r > 0 ? "+" : "−"}${Math.abs(r)}`;
  };
  const tone = (v: number | null | undefined) => v == null ? "text-gray-700" : v >= 0.5 ? "text-emerald-700" : v <= -0.5 ? "text-red-600" : "text-gray-700";
  return (
    <div>
      <div className="flex items-baseline justify-between gap-2 mb-1">
        <p className="text-sm font-bold text-[#1B3829]">
          {pace.net_exact != null ? <>Net <span className={tone(pace.net_exact)}>{f(pace.net_exact)}</span></> : "This week"}
          {pace.projected != null && pace.net_exact != null && Math.round(pace.projected) !== Math.round(pace.net_exact) && (
            <span className="text-[11px] font-semibold text-gray-500"> · on pace for {f(pace.projected)}</span>
          )}
        </p>
        {pace.days_left != null && (
          <span className="text-[10px] text-gray-500">{pace.days_left <= 1 ? "final day" : `${pace.days_left}d left`}</span>
        )}
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img" aria-label="Running net strokes this week">
        <line x1={padL} x2={W - padR + 4} y1={y(0)} y2={y(0)} stroke="#9CA3AF" strokeWidth={1} strokeDasharray="4 3" />
        <text x={W - padR + 6} y={y(0) + 3} fontSize={9} fill="#6B7280">even</text>
        {played.length > 1 && <polyline points={linePts} fill="none" stroke="#1B3829" strokeWidth={2} strokeLinejoin="round" />}
        {lastIdx >= 0 && last != null && pace.projected != null && lastIdx < 6 && (
          <line x1={x(lastIdx)} y1={y(last)} x2={x(6)} y2={y(pace.projected)} stroke="#1B3829" strokeWidth={1.5} strokeDasharray="2 4" opacity={0.7} />
        )}
        {played.map(d => (
          <circle key={d.date} cx={x(d.i)} cy={y(d.net as number)} r={d.i === lastIdx ? 3.5 : 2} fill="#1B3829" />
        ))}
        {pace.days.map((d, i) => (
          <text key={d.date} x={x(i)} y={H - 4} fontSize={9} textAnchor="middle"
                fill={i === lastIdx ? "#1B3829" : "#9CA3AF"} fontWeight={i === lastIdx ? 700 : 400}>{d.dow}</text>
        ))}
      </svg>
      {pace.sentence && <p className="text-[11px] text-gray-700 leading-relaxed mt-1">{pace.sentence}</p>}
      {pace.bands && pace.bands.length > 0 && (
        <div className="grid grid-cols-2 gap-1.5 mt-2">
          {pace.bands.map(b => (
            <div key={b.key} className={`rounded-lg bg-white border border-gray-100 px-2 py-1.5 ${b.status === "scored" ? "" : "opacity-60"}`}>
              <div className="flex items-baseline justify-between">
                <p className="text-[9px] uppercase tracking-wide font-semibold text-gray-500">{b.label}</p>
                <p className={`text-[12px] font-bold tabular-nums ${tone(b.strokes)}`}>{b.status === "scored" ? fmtStrokes(b.strokes) : "E"}</p>
              </div>
              <p className="text-[12px] font-semibold text-gray-800 leading-tight">{b.week_label}</p>
              <p className="text-[9px] text-gray-500">{b.status === "scored" ? `your usual: ${b.usual_label}` : b.status}</p>
            </div>
          ))}
        </div>
      )}
      <p className="text-[10px] text-gray-500 mt-2">
        The line is your running net; the dotted line is where Sunday lands at this pace. Steps and activity count full days only.
      </p>
    </div>
  );
}

/** Last week's frozen card — what the Monday text links to. */
function weekLabel(weekStart?: string | null): string {
  const d = weekStart ? new Date(weekStart + "T12:00:00") : null;
  return d && !isNaN(d.getTime()) ? `Week of ${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })}` : "This week";
}

function FinalCardPanel({ card, leagueName, onDismiss }: { card: FinalCard; leagueName: string; onDismiss: () => void }) {
  const rows = card.standings ?? [];
  const monday = card.week_start ? new Date(card.week_start + "T12:00:00") : null;
  const label = monday ? `Week of ${monday.toLocaleDateString(undefined, { month: "short", day: "numeric" })}` : "Last week";
  const loser = rows.find(r => r.user_id === card.loser_user_id);
  return (
    <div className="border-b border-gray-100 bg-[#f5f3ee]">
      <div className="px-5 py-3 flex items-center justify-between">
        <div>
          <p className="text-[10px] uppercase tracking-widest text-gray-500 font-semibold">Final card · {label}</p>
          <p className="text-xs text-gray-600">Seven full days, closed Monday morning</p>
        </div>
        <div className="flex items-center gap-3">
          <ShareCardButton
            spec={{
              leagueName,
              heading: "Final card",
              weekLabel: label,
              rows: rows.map(r => ({ name: r.name, net: r.net, on_hold: r.on_hold })),
              footnote: loser ? `Coffee's on ${(loser.name || "").split(" ")[0]}.` : undefined,
            }}
          />
          <button onClick={onDismiss} className="text-[11px] font-semibold text-[#1B3829] hover:underline">This week →</button>
        </div>
      </div>
      <div className="divide-y divide-gray-100 border-t border-gray-100 bg-white/60">
        {rows.map((r, i) => (
          <div key={r.user_id} className={`flex items-center gap-3 px-4 py-2 ${r.is_me ? "bg-[#1B3829]/5" : ""}`}>
            <span className="w-7 text-center text-sm font-bold">{i < 3 && !r.on_hold && r.net != null ? MEDAL[i] : ""}</span>
            <span className={`flex-1 text-sm truncate ${r.is_me ? "font-bold text-[#1B3829]" : "text-gray-700"}`}>{r.is_me ? "You" : r.name}</span>
            {r.on_hold ? (
              <span className="text-[11px] font-semibold text-gray-500">medical hold</span>
            ) : r.net != null ? (
              <span className={`text-sm font-bold tabular-nums ${r.net > 0 ? "text-emerald-700" : r.net < 0 ? "text-red-600" : "text-gray-700"}`}>
                {r.net > 0 ? "+" : ""}{r.net}
              </span>
            ) : (
              <span className="text-sm font-semibold text-gray-400">—</span>
            )}
            <span className="text-[11px] text-gray-600 tabular-nums">
              {r.score != null ? `${r.score} HS` : "— HS"}
            </span>
          </div>
        ))}
      </div>
      {loser && (
        <p className="px-5 py-2 text-[11px] text-gray-700">
          Coffee&apos;s on {loser.is_me ? "you" : loser.name}{card.settled ? " — settled" : ""}.
        </p>
      )}
    </div>
  );
}
