# Scheduled text prompts

The Monday, Wednesday and Friday texts are composed by Cowork scheduled tasks.
Claude cannot edit those live tasks, so since 2026-12-10 each task holds only
a short LOADER that reads its real prompt from the database:

    backend/text_prompts/<key>.md      the prompt (edit here)
        ↓  on every backend deploy (`_sync_text_prompts` in main.py)
    public.text_prompts (key, body)    one row per text
        ↓  first step of every run
    the scheduled task                 holds docs/scheduled-texts/loader-<key>.md

To change a text: edit the file in `backend/text_prompts/`, commit, push.
Render redeploys and the next run uses the new prompt. Nothing to paste.

## One-time setup (paste each loader once)

Sidebar → Scheduled → open the task → replace the whole prompt with the
contents of the loader file → save.

| Task (sidebar)                    | Paste this loader                   | Schedule     |
|-----------------------------------|-------------------------------------|--------------|
| Monday final card                 | `loader-monday-final-card.md`       | Mon 7:30 AM  |
| Wednesday midweek check-in        | `loader-wednesday-turn.md`          | Wed 4:00 PM  |
| Friday weekend game plan          | `loader-friday-weekend-plan.md`     | Fri 4:00 PM  |

Only change a loader if the task's key or the Supabase project changes.

## Checking what a task will use

    select key, updated_at, left(body, 80) from text_prompts order by key;

`updated_at` moves only when the file's text actually changed.

## History

2026-12-10 — prompts moved to `backend/text_prompts/` and loaded from the
database; every query pinned to `league_id = 1` (each league now has its own
standings row); PRONOUNS line; Monday card gains the "start their own league"
line. 2026-12-01 — midweek text moved from Tuesday to Wednesday; "the text has
no author". 2026-11-20 — rewritten for strokes-gained scoring, read finished
standings, no arithmetic. 2026-11-15 — THE CLOCK (Pacific date from SQL).
2026-11-09 — Jenna added. 2026-11-04 — NUMBER RULES. 2026-10-31 — week closes
Monday morning; Sunday text became the Monday final card.
