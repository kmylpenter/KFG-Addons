"""czytaj source "Okna" (Kamil 2026-12-11): in the car Android Auto lists the open Claude Code windows
(the tmux windows of the session shown in Termux) instead of a single "Najnowsza odpowiedź". Picking one
switches Termux to that window — through tmux itself, so it works with the phone's screen off — and
reads its newest reply; the media buttons, Vol+ and dictation then act on that window, as if he had
switched by hand. "Wyślij" in the car presses Enter in the window on top; dictation done in the car
with the screen off arrives here as text typed into it.

czytaj runs under Termux's uid (PRoot), so it opens tmux's private socket directly (same as
_speak._tmux_active_transcript_raw). Pure parsing (`parse`, `listing`) is separate from the tmux calls
so the selftest can check it without a tmux server.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess
import time

from czytaj_paths import TERMUX_HOME, TERMUX_PREFIX

SEP = "\t"
FMT = SEP.join(("#{session_attached}", "#{session_activity}", "#{session_name}", "#{window_id}",
                "#{window_index}", "#{window_active}", "#{pane_current_path}"))
SUBTITLE_CHARS = 90


def guest_path(path: str, home: str = TERMUX_HOME) -> str:
    """tmux reports Termux's native path; czytaj and Claude Code see PRoot's /root."""
    path = (path or "").strip()
    if path == home or path.startswith(home + "/"):
        return "/root" + path[len(home):]
    return path


def parse(out: str, home: str = TERMUX_HOME) -> "list[dict]":
    """`list-windows -a -F FMT` → the windows of the session shown in Termux (attached; when several
    are, the most recently active), in tmux order. A detached background session (auto-wznow, the
    watchdogs) is not his: it never shows up in the car."""
    rows = []
    for line in (out or "").splitlines():
        p = line.split(SEP)
        if len(p) < 7 or not p[0].isdigit() or int(p[0]) < 1:
            continue
        rows.append({"activity": int(p[1]) if p[1].isdigit() else 0, "session": p[2], "id": p[3],
                     "index": int(p[4]) if p[4].isdigit() else 0, "active": p[5] == "1",
                     "path": guest_path(p[6], home)})
    if not rows:
        return []
    shown = max(rows, key=lambda r: r["activity"])["session"]
    wins = [r for r in rows if r["session"] == shown]
    for r in wins:
        r["name"] = os.path.basename(r["path"].rstrip("/")) or r["path"] or f"Okno {r['index']}"
    return sorted(wins, key=lambda r: r["index"])


def _short(text: str, limit: int = SUBTITLE_CHARS) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"


def last_reply_time(transcript_path: str, tail_bytes: int = 524288) -> str:
    """Local HH:MM of the newest reply to Kamil ([_speak.is_reply]) in the transcript ("" when none in its
    tail) — when Claude last answered there (Kamil 2026-12-11: which window is fresh)."""
    return last_reply(transcript_path, tail_bytes)[0]


def _kamil_prompt(o: dict) -> bool:
    """A message Kamil sent (typed or dictated) — not a tool result, a hook's note, an interrupt or a
    slash command's echo."""
    from _speak import not_a_prompt
    if o.get("type") != "user" or not_a_prompt(o):   # a compaction summary is not his answer
        return False
    c = (o.get("message") or {}).get("content")
    texts = [c] if isinstance(c, str) else [x.get("text", "") for x in (c or [])
                                             if isinstance(x, dict) and x.get("type") == "text"]
    texts = [t.strip() for t in texts if t and t.strip()]
    return bool(texts) and not any(t.startswith(("[Request interrupted", "<command-", "<local-command", "<task-notification"))
                                   for t in texts)


def last_reply(transcript_path: str, tail_bytes: int = 524288) -> "tuple[str, bool]":
    """(HH:MM of the newest reply, whether Kamil already wrote back) — the car marks a window he has
    answered (Kamil 2026-12-13: so he doesn't answer the same message twice). Answered = a prompt of
    his after the last reply that ENDED a turn: a message mid-turn (a note, do_kamila) while Claude
    works on his answer keeps the mark (it vanished as soon as "pracuje" came)."""
    import datetime
    import json
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            lines = f.read().splitlines()
    except OSError:
        return "", False
    from _speak import is_reply, _do_kamila_text
    when = None        # the newest reply's time
    answered = None    # decided by whichever comes first going back: his prompt or a turn's end
    for raw in reversed(lines):
        if when is not None and answered is not None:
            break
        if answered is None and re.search(rb'"type":\s*"user"', raw):
            try:
                u = json.loads(raw)
            except ValueError:
                u = {}
            if u.get("type") == "user":
                if _kamil_prompt(u):
                    answered = True
                continue
        if b'"assistant"' not in raw or (b'"text"' not in raw and b'do_kamila' not in raw):
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        c = (o.get("message") or {}).get("content")
        if o.get("type") != "assistant" or not isinstance(c, list):
            continue
        stop = (o.get("message") or {}).get("stop_reason")
        # a reply to Kamil, not a note between tool calls — the same messages the queue holds (2026-12-12);
        # a do_kamila.py message counts too (18:18 shown at 18:34 while the newest came mid-turn)
        text = "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text").strip()
        if answered is None and text and stop != "tool_use":
            answered = False   # a turn ended after his last prompt
        if when is None and ((text and is_reply(stop, text)) or any(_do_kamila_text(x) for x in c)):
            ts = o.get("timestamp") or ""
            try:
                when = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
            except ValueError:
                when = ""
    return when or "", bool(answered)


# ── Not heard yet (Kamil 2026-12-18) ──────────────────────────────────────────────────────────────
# Claude often writes to him several times before he answers (an alarm wakes it, a background task
# ends): KmylTation wrote at 9:20, 10:50, 11:35 and 11:41 with no prompt of his between. A pick read
# only the newest, so 10:50 and 11:35 were never heard. A pick now reads every message since his last
# prompt that he has not heard from a pick before, oldest first; the list shows how many.
HEARD_FILE = os.path.expanduser("~/.claude/czytaj-heard.json")
UNHEARD_MAX = 5   # a long night of alarms is not read back whole: the newest five


def replies_since_prompt(transcript_path: str, tail_bytes: int = 524288) -> int:
    """How many messages to Kamil ([_speak.is_reply] / do_kamila) came after his last prompt."""
    import json
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            lines = f.read().splitlines()
    except OSError:
        return 0
    from _speak import is_reply, _do_kamila_text
    n = 0
    for raw in reversed(lines):
        if re.search(rb'"type":\s*"user"', raw):
            try:
                u = json.loads(raw)
            except ValueError:
                continue
            if _kamil_prompt(u):
                break
            continue
        if b'"assistant"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        c = (o.get("message") or {}).get("content")
        if o.get("type") != "assistant" or not isinstance(c, list):
            continue
        text = "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text").strip()
        if text and is_reply((o.get("message") or {}).get("stop_reason"), text):
            n += 1
        n += sum(1 for x in c if _do_kamila_text(x))
    return n


def _heard() -> dict:
    import json
    try:
        with open(HEARD_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def unheard_count(since_prompt: int, total: int, heard: "int | None") -> int:
    """Messages to read on a pick: those since his last prompt, minus what a pick already read
    ([heard] = how many messages the transcript had then; None = never picked)."""
    n = since_prompt if heard is None else min(since_prompt, max(0, total - heard))
    return max(0, min(n, UNHEARD_MAX))


def unheard(transcript_path: str, turns: "list[str]") -> int:
    if not transcript_path or not turns:
        return 0
    return unheard_count(replies_since_prompt(transcript_path), len(turns),
                         _heard().get(os.path.basename(transcript_path)))


def mark_heard(transcript_path: str, total: int) -> None:
    import json
    d = _heard()
    d[os.path.basename(transcript_path)] = total
    if len(d) > 50:   # old sessions out
        d = dict(list(d.items())[-50:])
    tmp = HEARD_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, HEARD_FILE)
    except OSError:
        pass


_COUNT_WORDS = {2: "Dwie nowe wiadomości", 3: "Trzy nowe wiadomości", 4: "Cztery nowe wiadomości",
                5: "Pięć nowych wiadomości"}


def several_text(raws: "list[str]") -> str:
    """The messages read on one pick, oldest first: "Trzy nowe wiadomości. … Kolejna. …"."""
    from _speak import strip_markdown, _truncate_to_sentence, SPEAK_MAX_CHARS
    parts = [_truncate_to_sentence(strip_markdown(r), SPEAK_MAX_CHARS) for r in raws]
    parts = [p.strip() for p in parts if any(ch.isalnum() for ch in p)]
    if len(parts) < 2:
        return parts[0] if parts else ""
    head = _COUNT_WORDS.get(len(parts), f"{len(parts)} nowych wiadomości")
    return head + ". " + " Kolejna. ".join(p if p.endswith((".", "!", "?", "…")) else p + "." for p in parts)


def several_target(transcript_path: str, k: int):
    """A stream target ([volume_watcher._kb_stream_start]) reading the last [k] messages together."""
    from _speak import _turn_texts, _readback_cache_path, _readback_cache_get
    raws = _turn_texts(transcript_path)[-k:]
    text = several_text(raws)
    session = os.path.basename(transcript_path)
    key = "\n\n".join(raws) + "\n#several"
    return lambda _n: (text, _readback_cache_path(session, key), _readback_cache_get(session, key)) if text \
        else ("", "", "")


def listing(wins: "list[dict]", info: "dict[str, dict] | None" = None) -> dict:
    """Rows for the car: title = the project, subtitle = the time of its last reply, on screen /
    writing, and the head of that reply. `info[id]` = {"head": str, "writing": bool, "time": "HH:MM"}
    (from the transcript; missing = unknown)."""
    info = info or {}
    items = []
    for w in wins:
        i = info.get(w["id"], {})
        tags = [i["time"]] if i.get("time") else []
        if w["active"]:
            tags.append("na ekranie")
        if i.get("asking"):
            tags.append("czeka na Ciebie")   # a question open, not writing (2026-12-15)
        elif i.get("writing"):
            tags.append("Claude pisze")
        if i.get("answered") and not i.get("asking"):
            tags.append("odpowiedziałeś")
        head = _short(i.get("head", ""))
        sub = " · ".join(tags)
        sub = f"{sub} — {head}" if sub and head else (sub or head or "brak odpowiedzi")
        items.append({"id": w["id"], "title": w["name"], "subtitle": sub, "active": w["active"]})
    return {"items": items, "count": len(items)}


# ── tmux ────────────────────────────────────────────────────────────────────────────────────────
_sock_cache = {"v": ""}


def _tmux_bin() -> str:
    return os.path.join(TERMUX_PREFIX, "bin", "tmux")


def tmux(*args: str, timeout: float = 4) -> "tuple[int, str]":
    """Run tmux on the first socket with a server behind it (a stale tmux-0 from PRoot has none)."""
    tb = _tmux_bin()
    if not os.path.isfile(tb):
        return 127, ""
    socks = ([_sock_cache["v"]] if _sock_cache["v"] else []) + \
        sorted(glob.glob(os.path.join(TERMUX_PREFIX, "var", "run", "tmux-*", "default")),
               key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    for sock in socks:
        try:
            r = subprocess.run([tb, "-S", sock, *args], capture_output=True, text=True, timeout=timeout)
        except (subprocess.SubprocessError, OSError):
            continue
        if r.returncode == 0:
            _sock_cache["v"] = sock
            return 0, r.stdout
    _sock_cache["v"] = ""
    return 1, ""


_last: dict = {"t": 0.0, "v": []}


def windows() -> "list[dict]":
    import time
    rc, out = tmux("list-windows", "-a", "-F", FMT)
    v = parse(out) if rc == 0 else []
    if v:
        _last.update(t=time.monotonic(), v=v)
    return v


# Claude Code's spinner line while it works — thinking, a tool, a hook, compacting, a handoff being
# loaded (Kamil 2026-12-13: after his message the session handed over and loaded the new one, and the
# car never showed "pracuje": the transcript stood still all that time, so it looked idle).
_BUSY_RE = re.compile(r"esc to interrupt|^\s*\S \w+… \(\d+m? ?\d*s", re.I)   # hint, or "● Infusing… (3m 1s"
_PANE_MARK = "@@czytaj-pane "


def screen_busy(screen: str) -> bool:
    """Claude is working in a pane: its spinner ("… esc to interrupt") is at the bottom."""
    tail = [ln for ln in screen.splitlines() if ln.strip()][-12:]
    return any(_BUSY_RE.search(ln) for ln in tail)


def windows_busy() -> "tuple[list[dict], dict[str, bool]]":
    """The windows and, for those listed last time, whether Claude works there by its screen — in ONE
    tmux call (each costs ~1 s from PRoot): list-windows ; display mark ; capture-pane … A window gone
    since breaks the chain → the plain listing, no screens (the transcript decides alone)."""
    import time
    args = ["list-windows", "-a", "-F", FMT]
    for wid in [w["id"] for w in _last["v"]]:
        args += [";", "display", "-p", "-t", wid, _PANE_MARK + wid, ";", "capture-pane", "-p", "-t", wid]
    rc, out = tmux(*args)
    if rc != 0:
        return windows(), {}
    head, *panes = out.split(_PANE_MARK)
    v = parse(head)
    if v:
        _last.update(t=time.monotonic(), v=v)
    busy = {}
    for p in panes:
        wid, _, screen = p.partition("\n")
        busy[wid.strip()] = screen_busy(screen)
    return v, busy


def windows_recent(max_age: float = 60.0) -> "list[dict]":
    """The last listed windows when fresh enough (each tmux call from PRoot costs ~1 s), else live.
    For a car tap on a window: its path is all that is needed, and windows rarely change."""
    import time
    if _last["v"] and time.monotonic() - _last["t"] < max_age:
        return _last["v"]
    return windows()


def message(turns: "list[str]", n: int) -> dict:
    """The whole n-th message back (1 = newest) of a window, for the lock-screen panel's reader
    (Kamil 2026-12-20: "after listening I want to glance at what was said"). Raw markdown — the
    phone draws it. n is clamped; no messages → n = 0. No side effects (nothing marked heard)."""
    if not turns:
        return {"n": 0, "count": 0, "text": ""}
    n = max(1, min(int(n), len(turns)))
    return {"n": n, "count": len(turns), "text": turns[-n]}


def message_of(win_id: str, n: int) -> dict:
    """/text?w=@3&n=2 → that window's n-th message back; w empty = the window on screen.
    {"ok", "id", "window", "n", "count", "text", "time" (the newest reply's), "writing"}."""
    from _speak import _resolve_active_transcript, _transcript_for_project, _turn_texts, claude_writing
    wins = windows_recent()
    w = next((x for x in wins if x["id"] == win_id), None) if win_id else \
        next((x for x in wins if x["active"]), None)
    t = _transcript_for_project(w["path"]) if w else ("" if win_id else _resolve_active_transcript())
    turns = _turn_texts(t) if t else []
    out = message(turns, n)
    out.update(ok=bool(turns), id=w["id"] if w else "", window=w["name"] if w else "",
               time=last_reply_time(t) if t else "", writing=bool(t) and claude_writing(t))
    return out


def window_info(wins: "list[dict]", busy: "dict[str, bool] | None" = None) -> "dict[str, dict]":
    """The head of each window's newest reply and whether Claude is still writing there: its
    transcript's turn not ended, or its screen showing the spinner ([busy], [windows_busy])."""
    busy = busy or {}
    from _speak import _transcript_for_project, _turn_texts, claude_asking, claude_writing, preview_head
    info = {}
    for w in wins:
        try:
            t = _transcript_for_project(w["path"])
            turns = _turn_texts(t) if t else []
            k = unheard(t, turns)
            info[w["id"]] = {"head": (f"({k} nowe) " if k > 1 else "") + (preview_head(turns[-1]) if turns else ""),
                             "writing": busy.get(w["id"], False) or (bool(t) and claude_writing(t)),
                             **dict(zip(("time", "answered"), last_reply(t) if t else ("", False)))}
            ask = claude_asking(t) if t else None
            if ask is not None:
                # Claude waits for Kamil (2026-12-15): not "writing"; the question is the head, its time
                # the reply time — a new time is what turns the window green in the car and the panel
                info[w["id"]].update(asking=True, writing=False,
                                     head=preview_head(ask["question"]) or info[w["id"]]["head"],
                                     time=_hhmm(ask["ts"]) or info[w["id"]].get("time", ""))
        except Exception:
            info[w["id"]] = {}
    return info


def _hhmm(ts: str) -> str:
    """An ISO timestamp from the transcript → local "HH:MM" ("" when unreadable)."""
    import datetime
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except (ValueError, AttributeError):
        return ""


def select(win_id: str) -> bool:
    """Show window `win_id` (e.g. "@3") in Termux — works with the screen off."""
    if not win_id.startswith("@") or not win_id[1:].isdigit():
        return False
    return tmux("select-window", "-t", win_id)[0] == 0


def next_id(wins: "list[dict]", delta: int = 1) -> str:
    """The window `delta` places after the one on screen (wrapping) — the car's "Okno" button
    (Kamil 2026-12-11: the Peugeot Boxer's Android Auto shows no browse list)."""
    if not wins:
        return ""
    i = next((k for k, w in enumerate(wins) if w["active"]), -1)
    return wins[(i + delta) % len(wins)]["id"]


def active_id() -> str:
    for w in windows():
        if w["active"]:
            return w["id"]
    return ""


# A Claude Code panel or question open over the input box (its footer): typed text lands in the
# panel — its letters are the panel's keys — and Enter acts there (Kamil 2026-12-13: /artifacts was
# left open in KmylTation, the car dictation went into the list and never reached Claude, so no
# "pracuje"). Lowercase "esc to interrupt" (Claude working) is NOT a panel and must not match.
_PANEL_RE = re.compile(r"Esc to (close|cancel|go back|exit)|Enter to (open|select|confirm)|x to dismiss")


def panel_open(screen: str) -> bool:
    """True when the bottom of a pane shows a panel/question footer instead of the input box."""
    tail = [ln for ln in screen.splitlines() if ln.strip()][-8:]
    return any(_PANEL_RE.search(ln) for ln in tail)


def _ready_for_text(wid: str) -> bool:
    """Leave tmux copy mode and close a Claude Code panel in `wid` before typing into it, so the
    text reaches the input box. One Esc per attempt, at most two; False = still not at the input."""
    for _ in range(3):
        rc, out = tmux("display", "-p", "-t", wid, "#{pane_in_mode}", ";", "capture-pane", "-p", "-t", wid)
        if rc != 0:
            return True   # can't look → type as before
        mode, _, screen = out.partition("\n")
        if mode.strip() == "1":
            tmux("send-keys", "-t", wid, "-X", "cancel")
        elif panel_open(screen):
            tmux("send-keys", "-t", wid, "Escape")
        else:
            return True
        time.sleep(0.4)
    return False


def send(text: str = "", enter: bool = False, win_id: str = "") -> "tuple[bool, str]":
    """Type `text` (literally) and/or press Enter in window `win_id` — the one on screen when the
    car dictation stopped (Kamil 2026-12-11: he switched windows while it was transcribed and the
    message landed in the other one) — or, without it, the window on top. → (ok, window name)."""
    wins = windows()
    w = next((x for x in wins if x["id"] == win_id), None) if win_id else None
    w = w or next((x for x in wins if x["active"]), None)
    if not w:
        return False, ""
    ok = _ready_for_text(w["id"])
    if ok and text:
        ok = tmux("send-keys", "-t", w["id"], "-l", text)[0] == 0
    if ok and enter:
        ok = tmux("send-keys", "-t", w["id"], "Enter")[0] == 0
    return ok, w["name"]
