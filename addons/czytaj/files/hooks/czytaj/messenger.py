"""czytaj source "Messenger" (Kamil 2026-12-12): Facebook Messenger messages that came to him, read in the
car by czytaj's voice, answered by dictation — like the Claude Code windows.

Facebook has no API for a personal inbox, so the messages come from the phone's notifications: the Voice
Keyboard's notification listener (MessengerListener) reads Messenger's notifications (conversation,
sender, text, time) and POSTs the conversations here (POST /messenger, localhost only). The reply goes
back the same way it would from the notification's own "Odpowiedz" — the keyboard keeps that action;
nothing here sends anything.

Stored in RUN_DIR (not shared storage): {"conversations": [{key, title, messages: [{who, text, at}]}]},
the newest conversation first — the keyboard's order, which its reply side counts the item n by.
Same shape as sztab.py / trener.py (load / items / preview / listing).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

PREVIEW_CHARS = 220
MAX_CONVERSATIONS = 20
MAX_MESSAGES = 8          # read per conversation: the newest ones
MAX_BODY = 512 * 1024

_lock = threading.Lock()


def _run_dir() -> str:
    from czytaj_paths import RUN_DIR
    return RUN_DIR


def store_path() -> str:
    return os.environ.get("CZYTAJ_MESSENGER_STORE") or os.path.join(_run_dir(), "messenger.json")


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def save(body: bytes) -> int:
    """POST /messenger: the keyboard's snapshot. Returns how many conversations were kept."""
    if len(body) > MAX_BODY:
        raise ValueError("too big")
    d = json.loads(body.decode("utf-8"))
    convs = []
    for c in (d.get("conversations") or [])[:MAX_CONVERSATIONS]:
        if not isinstance(c, dict) or not c.get("key"):
            continue
        msgs = [{"who": _clean(m.get("who"))[:80], "text": str(m.get("text") or "")[:4000],
                 "at": int(m.get("at") or 0)}
                for m in (c.get("messages") or []) if isinstance(m, dict) and _clean(m.get("text"))]
        if msgs:
            convs.append({"key": str(c["key"])[:200], "title": _clean(c.get("title"))[:120] or "Messenger",
                          "messages": msgs[-MAX_MESSAGES:]})
    p = store_path()
    with _lock:
        seen = status().get("seen") or {}
        for pkg, ms in (d.get("seen") or {}).items():
            if isinstance(pkg, str) and re.fullmatch(r"[\w.]{1,120}", pkg):
                seen[pkg] = max(int(ms or 0), int(seen.get(pkg) or 0))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"conversations": convs, "seen": seen, "saved": time.time()}, f, ensure_ascii=False)
        os.replace(tmp, p)
    return len(convs)


def status() -> dict:
    """GET /messenger/status — for the keyboard's Start page: {seen: {package: last ms}, saved: s}."""
    try:
        with open(store_path(), encoding="utf-8") as f:
            d = json.load(f)
        return {"seen": d.get("seen") or {}, "saved": d.get("saved") or 0}
    except (OSError, ValueError):
        return {"seen": {}, "saved": 0}


def load(refresh: bool = False) -> "tuple[list, str]":
    try:
        with open(store_path(), encoding="utf-8") as f:
            return json.load(f).get("conversations") or [], "fresh"
    except (OSError, ValueError):
        return [], "none"


def _hhmm(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000)) if ms else ""


def head(text: str, limit: int = PREVIEW_CHARS) -> str:
    t = _clean(text)
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return t


_URL = re.compile(r"https?://([^/\s]+)\S*")


def _spoken(text: str) -> str:
    """For the ear: a link becomes "link do strony <host>"; Messenger cuts long messages in its
    notification at ~250 characters with "..." — say so, the rest is only in Messenger (2026-12-12)."""
    t = _URL.sub(lambda m: "link do strony " + m.group(1).split(":")[0], text.strip())
    if t.endswith(("...", "…")):
        t = t.rstrip(".… ") + ". Dalszy ciąg tylko w Messengerze."
    return t


def items(data: list) -> "list[dict]":
    """One item per conversation: title "Name · 12:41 · the last message", read as who said what."""
    out = []
    for c in data or []:
        msgs = c.get("messages") or []
        if not msgs:
            continue
        last = msgs[-1]
        mowa = [f"Messenger, {c['title']}."]
        prev = None
        for m in msgs:
            who = m.get("who") or c["title"]
            if who != prev:
                mowa.append(f"{who}" + (f", {_hhmm(m.get('at', 0))}" if m.get("at") else "") + ":")
                prev = who
            mowa.append(_spoken(m["text"]))
        out.append({"id": c["key"], "kind": "messenger",
                    "title": " · ".join(x for x in (c["title"], _hhmm(last.get("at", 0)), _clean(last["text"])) if x),
                    "speak": "\n".join(mowa), "opcje": []})
    return out


def preview(lst: "list[dict]", n: int, state: str = "") -> dict:
    if not lst:
        return {"n": 0, "count": 0, "text": "", "older": "", "newer": "", "writing": False,
                "src": "messenger", "state": state}
    n = max(1, min(int(n), len(lst)))
    h = lambda k: head(lst[k - 1]["title"]) if 1 <= k <= len(lst) else ""
    it = lst[n - 1]
    return {"n": n, "count": len(lst), "text": h(n), "older": h(n + 1), "newer": h(n - 1), "writing": False,
            "src": "messenger", "state": state, "id": it["id"], "kind": it["kind"], "opcje": []}


def listing(lst: "list[dict]", state: str = "") -> dict:
    return {"src": "messenger", "state": state, "count": len(lst),
            "items": [{"n": i, "id": it["id"], "kind": it["kind"], "title": head(it["title"], 120)}
                      for i, it in enumerate(lst, 1)]}
