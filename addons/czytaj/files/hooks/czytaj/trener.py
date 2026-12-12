"""czytaj source "Trener" (Kamil 2026-12-12): in the car, next to Sztab, a folder with the MaratonKiller
coach's answers — the same conversations the app's Trener tab shows (`bieg.coach.rozmowy`: quick answers
and reviews that answered a question), newest first. An item reads the answer and its "Odpowiedź w
całości" section; the row shows when and the start of Kamil's question.

Same shape as sztab.py (load / items / preview / listing), so the watcher serves both the same way. The
notes are files in the MaratonKiller repo (thoughts/coach), read through its own parser — nothing is
marked as seen, the app's gold glow stays until he opens the tab.
"""
from __future__ import annotations

import os
import re
import sys

PREVIEW_CHARS = 220
LIMIT = 12


def _repo() -> str:
    for p in (os.environ.get("CZYTAJ_MARATON_REPO"), "/root/projekty/MaratonKiller",
              os.path.expanduser("~/projekty/MaratonKiller")):
        if p and os.path.isfile(os.path.join(p, "bieg", "coach.py")):
            return p
    return ""


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _plain(md: str) -> str:
    try:
        from _speak import strip_markdown
        return strip_markdown(md)
    except Exception:
        return re.sub(r"[*_`#>]+", "", md or "")


def _rozmowy() -> list:
    repo = _repo()
    if not repo:
        raise RuntimeError("no MaratonKiller repo (set CZYTAJ_MARATON_REPO)")
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from bieg import coach
    return [(etykieta, pola, coach.rozwiniecie(pola)) for etykieta, pola in coach.rozmowy(limit=LIMIT)]


def load(refresh: bool = False) -> "tuple[list, str]":
    """(conversations, state): fresh | none (no repo / parse failed). Local files: no cache needed."""
    try:
        return _rozmowy(), "fresh"
    except Exception as e:
        try:
            from _speak import _log
            _log("TRENER", "load-fail", repr(e)[:300])
        except Exception:
            pass
        return [], "none"


def items(data: list) -> "list[dict]":
    """Each item: {id, kind "odpowiedz", title (when · the question's start), speak, opcje []}."""
    out = []
    for i, (kiedy, pola, dalej) in enumerate(data or [], 1):
        pyt = _clean(_plain(pola.get("Pytanie", "")))
        odp = _plain(pola.get("Odpowiedź", "")).strip()
        if not odp:
            continue
        mowa = [f"Odpowiedź trenera z {kiedy}."]
        if pyt:
            q = head(pyt, 90).rstrip("…").rstrip()
            mowa.append("Na pytanie: " + q + ("" if q[-1:] in ".?!" else "."))
        mowa.append(odp)
        if dalej.strip():
            mowa.append("W całości. " + _plain(dalej).strip())
        out.append({"id": f"trener-{kiedy}", "kind": "odpowiedz",
                    "title": f"{kiedy} · {pyt or _clean(odp)}",
                    "speak": "\n".join(mowa), "opcje": []})
    return out


def head(text: str, limit: int = PREVIEW_CHARS) -> str:
    t = _clean(text)
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return t


def preview(lst: "list[dict]", n: int, state: str = "") -> dict:
    """The keyboard card's shape, as sztab.preview (n = 1 is the newest answer)."""
    if not lst:
        return {"n": 0, "count": 0, "text": "", "older": "", "newer": "", "writing": False,
                "src": "trener", "state": state}
    n = max(1, min(int(n), len(lst)))
    h = lambda k: head(lst[k - 1]["title"]) if 1 <= k <= len(lst) else ""
    it = lst[n - 1]
    return {"n": n, "count": len(lst), "text": h(n), "older": h(n + 1), "newer": h(n - 1), "writing": False,
            "src": "trener", "state": state, "id": it["id"], "kind": it["kind"], "opcje": []}


def listing(lst: "list[dict]", state: str = "") -> dict:
    """The Android Auto folder (GET /list?src=trener): one row per answer, newest first."""
    return {"src": "trener", "state": state, "count": len(lst),
            "items": [{"n": i, "id": it["id"], "kind": it["kind"], "title": head(it["title"], 120)}
                      for i, it in enumerate(lst, 1)]}
