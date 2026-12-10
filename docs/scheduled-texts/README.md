# Scheduled text prompts (paste into the live Cowork tasks)

The live BackNine text tasks run in a store Claude's session can't edit, so
when the prompt changes, the new text lands here and David pastes it in:

Sidebar → Scheduled → open the task → edit the prompt → replace everything
with the contents of the matching file → save.

| Task (sidebar)                              | File                    | Schedule       |
|---------------------------------------------|-------------------------|----------------|
| BackNine Sunday scoreboard text → rename to **Monday final card** | `monday-final-card.md` | **Mon 7:30 AM** (was Sun 4 PM) |
| BackNine Tuesday midweek check-in text → rename to **Wednesday midweek check-in** | `wednesday-turn.md` | **Wed 4:00 PM** (was Tue 4 PM) |
| BackNine Friday weekend game plan text      | `friday-weekend-plan.md`| Fri 4:00 PM    |

Last change: 2026-12-10 (b) — each league now has its own standings row, so all three prompts read `league_id = 1` (the founding league); the Monday card gains a "start their own league" line above the Full board link. PASTE ALL THREE BEFORE A SECOND LEAGUE EXISTS, or the texts may read another group's card. Earlier the same day — PRONOUNS line added and the instructions no longer assume every player is "he" (the league is open to anyone); paste all three. Earlier: 2026-12-01 — the midweek text moves from Tuesday to Wednesday 4 PM (Tuesday had one full day on the card; every net was between +1 and −1): reschedule the task and paste `wednesday-turn.md`. "The text has no author" rule added to all three, so paste Monday and Friday again too. Earlier: 2026-11-20 — all three REWRITTEN for strokes-gained scoring: they read finished standings the server writes (`league_live_standings`, `coffee_ledger.final_standings`) and do no arithmetic; no more par or gross. Paste all three. Earlier: 2026-11-15 — THE CLOCK rule in all three (Pacific date from SQL, never the UTC server date; today is always partial). Earlier: 2026-11-09 — Jenna B. added to all three (four-player field, "4th ·" row, median par for players with under 20 days). Earlier: 2026-11-04 — NUMBER RULES in all three (one number per read, rounded, no "bedtime spread" or decimals), Tuesday compares to the final card not "Sunday". Earlier: 2026-10-31 — the week now closes Monday morning: the Sunday text becomes the Monday final card (reschedule the task to Monday 7:30 AM and paste the new prompt); it reads the frozen card the server writes at 6 AM Pacific. Earlier: Tuesday and Friday rank by NET like Sunday; Josh added to all three (three-player field,
🥉, ties share a medal); Friday text now does the week-as-bank-account
math and ends with a `Your week:` link that opens the pace chart.
