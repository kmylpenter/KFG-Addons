"""The weekly Claude limit for the phone's lock-screen panel and the Android Auto list (Kamil 2026-12-15).

Reads the same cache the Claude Code status line renders (~/.claude/usage-cache.json, written by
statusline-wrapper.mjs and ~/.claude/usage/pace.sh) and says it in words: how much of the 7-day
limit is used, the projection for the whole week, when it resets. Zero network — only the file.
The car app shows the strings as they come, so wording changes here need no new car APK.

Status (pace.sh): OK = on pace, LOW = the week will end with limit left over (the status line's
red ⚠), GRACE = the window just reset (projection not yet meaningful), STALE = no fresh data.
"""
from __future__ import annotations

import json
import os
import time

OLD_S = 2 * 3600   # the status line trusts the cache this long


def cache_path() -> str:
    return os.environ.get("CLAUDE_USAGE_CACHE_FILE") or os.path.expanduser("~/.claude/usage-cache.json")


def _dur(s: float) -> str:
    """Seconds → "1 d 23 h" / "5 h 10 min" / "40 min"."""
    s = max(0, int(s))
    d, h, m = s // 86400, (s % 86400) // 3600, (s % 3600) // 60
    if d:
        return f"{d} d {h} h"
    if h:
        return f"{h} h {m} min"
    return f"{m} min"


def _arrow(status, proj, old: bool) -> str:
    if status in ("OK", "LOW") and proj is not None:
        return f"→ {round(proj)}%"
    if status == "GRACE":
        return "→ …"
    return "→ ?" if proj is not None or old else ""


def summary(cache: dict | None, now: float | None = None) -> dict:
    """The panel's and the car's words for [cache] (usage-cache.json as a dict)."""
    now = time.time() if now is None else now
    sd = (cache or {}).get("seven_day") or {}
    pace = (cache or {}).get("pace") or {}
    used = pace.get("used_hwm") if pace.get("used_hwm") is not None else sd.get("used_pct")
    if used is None:
        return {"ok": False, "title": "Limit tygodnia: brak danych", "sub": "otwórz sesję Claude Code",
                "short": "—", "arrow": "", "status": "NONE", "reset": ""}
    used = round(used)
    age = now - float((cache or {}).get("fetched_at_epoch") or 0)
    old = age > OLD_S
    reset_at = sd.get("resets_at_epoch")
    status = pace.get("status") or ""
    proj = pace.get("projection_pct")
    if reset_at and now >= reset_at:   # the week rolled over since: the numbers belong to the old one
        status, proj, old = "STALE", None, True
    arrow = "" if used >= 100 else _arrow(status, proj, old)
    if used >= 100:
        eu = (cache or {}).get("extra_usage") or {}
        tone = "OVER"
        arrow = "⚡ extra" if eu.get("is_enabled") else "⛔ wyczerpany"
    else:
        tone = status if status in ("OK", "LOW", "GRACE") else "STALE"
    reset = ("" if not reset_at else f"reset za {_dur(reset_at - now)}" if now < reset_at
             else "nowy tydzień — czekam na dane")
    parts = [reset] if reset else []
    for b in (cache or {}).get("model_scoped") or []:
        if b and b.get("display_name") and b.get("used_pct") is not None:
            v = round(b["used_hwm"] if b.get("used_hwm") is not None else b["used_pct"])
            p = b.get("projection_pct")
            parts.append(f"{b['display_name']} {v}%" + (f" → {round(p)}%" if p is not None and b.get("status") in ("OK", "LOW") else ""))
    if old:
        parts.append(f"dane sprzed {_dur(age)}")
    short = f"{used}% {arrow}".strip()
    return {"ok": True, "used": used, "proj": None if proj is None else round(proj), "status": tone,
            "short": short, "arrow": arrow, "reset": reset, "old": old,
            "title": f"Limit tygodnia {short}", "sub": " · ".join(parts)}


def read(path: str | None = None, now: float | None = None) -> dict:
    try:
        with open(path or cache_path(), encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = None
    return summary(cache if isinstance(cache, dict) else None, now)
