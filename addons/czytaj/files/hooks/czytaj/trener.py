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
PORT = 8877   # MaratonKiller's `bieg serve` (bieg/config.py DEFAULT_PORT)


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


# ── A question to the coach (Kamil 2026-12-16: in the car, Trener picked, Nagraj asks him — a run report
# from the road). The same door as the app's "Zapytaj trenera": POST /trener/teraz saves the question
# and wakes the coach at once; the answer lands in the Trener list in a few minutes. ──

def _post(port: int, path: str, text: str, timeout: float) -> str:
    """POST the form like the app's button; → the redirect's query ("msg=…" / "err=…"), not followed."""
    import urllib.error
    import urllib.parse
    import urllib.request

    class _Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST",
                                 data=urllib.parse.urlencode({"q": text}).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        r = urllib.request.build_opener(_Stay).open(req, timeout=timeout)
        loc = r.headers.get("Location", "")
    except urllib.error.HTTPError as e:   # the 303 itself, not followed
        loc = e.headers.get("Location", "") if e.code in (301, 302, 303, 307) else ""
        if not loc:
            raise
    return urllib.parse.urlparse(loc).query


def _said(query: str) -> "tuple[str, str]":
    import urllib.parse
    q = urllib.parse.parse_qs(query)
    return (q.get("msg") or [""])[0], (q.get("err") or [""])[0]


def ask(text: str, port: "int | None" = None, timeout: float = 10.0, queue=None) -> dict:
    """Send [text] to the coach. → {ok, msg (said on the card), how: teraz | kolejka | plik}.
    The server busy with an answer → the question waits in its queue (/trener/pytanie); the server
    down → straight into the repo's pytanie.md through bieg.coach ([queue], for tests), answered at the
    evening tick."""
    text = " ".join((text or "").split())
    if not text:
        return {"ok": False, "msg": "Puste pytanie — nic nie wysłałem", "how": ""}
    port = port or int(os.environ.get("CZYTAJ_MARATON_PORT") or PORT)
    try:
        msg, err = _said(_post(port, "/trener/teraz", text, timeout))
        if "już pracuje" in msg:   # nothing saved: the coach is answering something else right now
            msg, err = _said(_post(port, "/trener/pytanie", text, timeout))
            return {"ok": not err, "msg": err or "Trener właśnie odpowiada — pytanie czeka w kolejce", "how": "kolejka"}
        if err and "wpisz" in err:
            return {"ok": False, "msg": err, "how": ""}
        # err otherwise = saved, but no quick answer (the model unreachable): it says when instead
        return {"ok": True, "msg": err or "Wysłane do trenera — odpowie za kilka minut", "how": "teraz"}
    except Exception as e:
        try:
            from _speak import _log
            _log("TRENER", "ask: server", port, "unreachable", repr(e)[:200])
        except Exception:
            pass
    try:
        if queue is None:
            repo = _repo()
            if not repo:
                raise RuntimeError("no MaratonKiller repo")
            if repo not in sys.path:
                sys.path.insert(0, repo)
            from bieg import coach
            queue = coach.ask
        queue(text)
        return {"ok": True, "msg": "Serwer biegu śpi — pytanie zapisane, trener odpowie wieczorem", "how": "plik"}
    except Exception as e:
        return {"ok": False, "msg": "Nie poszło do trenera: " + repr(e)[:80], "how": ""}
