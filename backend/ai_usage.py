"""
ai_usage — every Anthropic call leaves a row (2026-12-02).

David: "We are burning through more Coach credits." Nothing recorded
which surface called the model, how often, or how many tokens it used;
the only evidence was the cached output tables. Importing this module
wraps `Messages.create` once, so all fifteen call sites are counted
without touching them. The surface is the calling module's name
(briefing, chat, nutrition_ai, …).

Rows go to `public.ai_usage` on a background thread: a logging failure
or a slow write can never delay or break a Coach Al reply.

  select surface, model, count(*), sum(input_tokens), sum(output_tokens)
  from ai_usage where created_at > now() - interval '7 days' group by 1, 2;
"""

from __future__ import annotations

import logging
import os
import sys
import threading

log = logging.getLogger("backnine.ai_usage")
_installed = False


def _write(row: dict) -> None:
    try:
        from supabase import create_client
        url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_KEY")
        if not url or not key:
            return
        create_client(url, key).table("ai_usage").insert(row).execute()
    except Exception as exc:  # never swallow silently, never raise
        log.warning("ai_usage write failed: %r", exc)


def _record(surface: str, model, response, error: str | None = None) -> None:
    try:
        u = getattr(response, "usage", None)
        row = {
            "surface": surface[:60],
            "model": str(model or getattr(response, "model", "") or "")[:80],
            "input_tokens": int(getattr(u, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(u, "output_tokens", 0) or 0),
            "stop_reason": (getattr(response, "stop_reason", None) or error or "")[:60] or None,
        }
        log.info("ai call surface=%s model=%s in=%s out=%s stop=%s", row["surface"], row["model"],
                 row["input_tokens"], row["output_tokens"], row["stop_reason"])
        threading.Thread(target=_write, args=(row,), daemon=True).start()
    except Exception as exc:
        log.warning("ai_usage record failed: %r", exc)


def install() -> None:
    global _installed
    if _installed:
        return
    try:
        from anthropic.resources.messages import Messages
    except Exception as exc:
        log.warning("ai_usage: anthropic not importable (%r) — calls will not be counted", exc)
        return
    orig = Messages.create

    def create(self, *args, **kwargs):
        try:
            surface = sys._getframe(1).f_globals.get("__name__", "?")
        except Exception:
            surface = "?"
        try:
            resp = orig(self, *args, **kwargs)
        except Exception as exc:
            _record(surface, kwargs.get("model"), None, error=f"error:{type(exc).__name__}")
            raise
        _record(surface, kwargs.get("model"), resp)
        return resp

    Messages.create = create
    _installed = True


install()
