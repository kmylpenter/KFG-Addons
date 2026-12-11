"""czytaj source "Sztab" (Kamil 2026-12-09): in the car he listens to what he reads every morning in the
Terminator's Sztab tab — the morning report, the night cards addressed to him and the loops' open
questions with their A/B/C answers — instead of the Claude Code window.

One backend call gives all of it: `kmyl_api.py getPoranek '["YYYY-MM-DD"]'` (Dzienne-petle/loops, the
same call the Sztab page makes) → {raport, aktualizacja, karty, cqPytania}. The answer is cached in
RUN_DIR (TTL SZTAB_TTL_S); a failed fetch reads the last good copy, so a dead spot on the road does not
silence the list.

Items, in Sztab's own order: the report (and its update, when there is one), then the night cards, then
the questions. A question is spoken as its header, an example when the text has one, and the A/B/C
variants (the recommended one marked) — the full text is far too long for the road (67 questions on
2026-12-09: ≈50 min in full, ≈11 min as header + variants).

`dog_opcje` is a line-by-line port of `dogOpcje` (Terminator-Umowy/GoogleAppsScript/dog-opcje.html,
smoke `.dog_opcje_smoke.js`): the same rule finds the same variants, so the letter he answers in the car
means what the button means in Sztab. The selftest carries the smoke's cases.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time

SZTAB_TTL_S = 300.0          # a newer answer than this is served without asking the backend again
FETCH_TIMEOUT_S = 120        # GAS cold start + a 300 kB answer on a weak link
OPCJA_ZNAKI = 110            # DOG_OPCJA_ZNAKI: the button's short label (kept for the card)
PREVIEW_CHARS = 220

_lock = threading.Lock()


def _run_dir() -> str:
    from czytaj_paths import RUN_DIR
    return RUN_DIR


def cache_path() -> str:
    return os.environ.get("CZYTAJ_SZTAB_CACHE") or os.path.join(_run_dir(), "sztab.json")


def _kmyl_api() -> str:
    """The loops' backend client (app key, GAS redirect handling). CZYTAJ_KMYL_API wins."""
    for p in (os.environ.get("CZYTAJ_KMYL_API"), "/root/projekty/Dzienne-petle/loops/kmyl_api.py",
              os.path.expanduser("~/projekty/Dzienne-petle/loops/kmyl_api.py")):
        if p and os.path.isfile(p):
            return p
    return ""


# ── variants A/B/C (port of dogOpcje) ──────────────────────────────────────────────────────────
_OPC_RE = re.compile(r"(^|[\s;:.,])(?:\(([A-D])\)(?=\s)|([A-D])(?=\s*(?:\([^)]{1,30}\)\s*)?[—–-]\s))")
_POL_RE = re.compile(r"^\((?:polecam|polecane|zalecam|rekomend[^)]*)[^)]*\)\s*", re.I)
_LAST_CUT = re.compile(r"[.!?…]\s+(?=[A-ZĄĆĘŁŃÓŚŹŻ„\"])")


def dog_opcje(txt) -> "list[dict]":
    """[{lit, opis, krotki, polecane}] — the LAST run of consecutive letters from A with ≥2 variants,
    [] otherwise. Same result as dogOpcje for the same text."""
    t = re.sub(r"\s+", " ", "" if txt is None else str(txt))
    ciagi, biez = [], []
    for m in _OPC_RE.finditer(t):
        lit = m.group(2) or m.group(3)
        z = {"lit": lit, "od": m.start() + len(m.group(1)), "opis": m.end()}
        if lit == "A":
            if biez:
                ciagi.append(biez)
            biez = [z]
        elif biez and ord(lit) == ord(biez[-1]["lit"]) + 1:
            biez.append(z)
    if biez:
        ciagi.append(biez)
    k = len(ciagi) - 1
    while k >= 0 and len(ciagi[k]) < 2:
        k -= 1
    if k < 0:
        return []
    zn = ciagi[k]
    koniec = ciagi[k + 1][0]["od"] if k + 1 < len(ciagi) else len(t)
    out = []
    for i, z in enumerate(zn):
        opis = t[z["opis"]:(zn[i + 1]["od"] if i + 1 < len(zn) else koniec)].strip()
        polecane = False
        pm = _POL_RE.match(opis)
        if pm:
            polecane, opis = True, opis[pm.end():]
        opis = re.sub(r"^[—–-]\s*", "", opis)
        if i + 1 == len(zn):
            opis = _LAST_CUT.split(opis)[0]
        opis = re.sub(r"[\s;,.]+$", "", opis)
        opis = re.sub(r"\s+(?:albo|lub|czy)$", "", opis, flags=re.I)
        krotki = opis
        if len(opis) > OPCJA_ZNAKI:
            krotki = re.sub(r"\s+\S*$", "", opis[:OPCJA_ZNAKI - 1]) + "…"
        out.append({"lit": z["lit"], "opis": opis, "krotki": krotki, "polecane": polecane})
    return out


def odpowiedz_z_wyboru(tekst: str, lit: str, dopisek: str = "") -> str:
    """dogOdpowiedzZWyboru: the letter + the variant's full text (+ what he added). '' = no such
    variant. This is what the loop receives, the same as a click in Sztab."""
    o = [x for x in dog_opcje(tekst) if x["lit"] == lit]
    if not o:
        return ""
    d = (dopisek or "").strip()
    return o[0]["lit"] + " — " + o[0]["opis"] + (". Dopisek: " + d if d else "")


# ── what is spoken ─────────────────────────────────────────────────────────────────────────────
_SENT = re.compile(r"(?<=[.!?…])\s+(?=[A-ZĄĆĘŁŃÓŚŹŻ„\"(])")


def przyklad(txt: str) -> str:
    """The sentence that gives an example ("Przykład: …", "Na przykład …"), or ''. The loops write
    it inside the text; the night cards have it as a field (scenariusz)."""
    for s in _SENT.split(re.sub(r"\s+", " ", txt or "")):
        m = re.match(r"^(?:Na\s+)?[Pp]rzykład(?:owo)?\b[\s:,—–-]*(.+)$", s.strip())
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _mowa(s: str) -> str:
    """Signs Piper reads badly or not at all, as words: "Tak = x" → "Tak: x", "a → b" → "a, potem b"."""
    s = re.sub(r"\s*=\s*", ": ", s)
    s = re.sub(r"\s*(?:→|->)\s*", ", potem ", s)
    return s


_TAK_NIE = re.compile(r"\bTak\s*=.*\bNie\s*=", re.S)


def _zdanie(s: str) -> str:
    s = _clean(s)
    return s if not s or s[-1] in ".!?…" else s + "."


_MIESIACE = ("stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca", "lipca", "sierpnia",
             "września", "października", "listopada", "grudnia")
_STAN = {"ok": "wszystko w porządku", "uwaga": "uwaga", "awaria": "awaria", "w_toku": "w toku"}


def _dzien(ymd: str) -> str:
    m = re.match(r"^\d{4}-(\d{2})-(\d{2})$", ymd or "")
    return f"{int(m.group(2))} {_MIESIACE[int(m.group(1)) - 1]}" if m else (ymd or "")


def _raport_mowa(r: dict, tytul: str) -> str:
    parts = [f"{tytul} z {_dzien(r.get('data', ''))}."]
    if r.get("stan"):
        parts.append("Stan: " + _STAN.get(r["stan"], r["stan"]) + ".")
    if r.get("podsumowanie"):
        parts.append(_zdanie(r["podsumowanie"]))
    for s in r.get("sekcje") or []:
        akapity = [_zdanie(a.get("tekst")) for a in (s.get("akapity") or []) if _clean(a.get("tekst"))]
        if akapity:
            parts.append(_zdanie(s.get("tytul") or "Sekcja") + " " + " ".join(akapity))
    dok = [_zdanie(x.get("tekst")) for x in (r.get("do_dokonczenia") or []) if _clean(x.get("tekst"))]
    if dok:
        parts.append("Do dokończenia. " + " ".join(dok))
    return " ".join(parts)


def _raport_tytul(r: dict, nazwa: str) -> str:
    """The row / card head: what it is first ("Raport poranny, 9 grudnia"), then the summary — the
    summary alone ("Wznów go w Budzie…") did not say it was the report (Kamil 2026-12-09)."""
    t = nazwa + (", " + _dzien(r["data"]) if r.get("data") else "")
    p = _clean(r.get("podsumowanie"))
    return t + (" — " + p if p else "")


def _opcje_mowa(op: "list[dict]") -> str:
    if not op:
        return ""
    return "Warianty. " + " ".join(
        f"{o['lit']}{', polecany' if o['polecane'] else ''}: {_zdanie(o['opis'])}" for o in op)


_ZALECAM = re.compile(r"^\s*zalecam\s*:\s*", re.I)
_REF = re.compile(r"\s*\((?:FB|CQ|DP|NOC)-[^)]*\)")


def _temat(tekst: str) -> str:
    """The topic a loop question opens with ("ZOHO SIGN / korekta (FB-6fe315f9) — …" → "Zoho Sign /
    korekta"); "" when the text does not open with one."""
    head = tekst.split(" \u2014 ", 1)[0] if " \u2014 " in tekst[:90] else ""
    head = _REF.sub("", head).strip(" :.-")
    if len(head) > 45 or ". " in head:   # a sentence, not a topic
        return ""
    return " ".join(w.capitalize() if w.isupper() and len(w) > 3 else w for w in head.split())


def etykieta(it: dict) -> str:
    """The row in the car (Kamil 2026-12-11: 69 rows that all began "Zalecam: odpisz…", nothing said
    what each was about): where it belongs first, then what it asks — without the "Zalecam:"."""
    gdzie = it.get("gdzie", "")
    co = _ZALECAM.sub("", it.get("co") or it.get("title", ""))
    co = co[:1].upper() + co[1:]
    return f"{gdzie}: {co}" if gdzie else co


def items(data: dict) -> "list[dict]":
    """The reading list built from one getPoranek answer. Each item: {id, kind (raport|karta|cq),
    title (card head), speak (what is read), opcje (A/B/C for an answer)}."""
    out = []
    r = (data or {}).get("raport")
    if isinstance(r, dict) and r:
        out.append({"id": "raport-" + str(r.get("data", "")), "kind": "raport",
                    "title": _raport_tytul(r, "Raport poranny"),
                    "speak": _raport_mowa(r, "Raport poranny"), "opcje": []})
    a = (data or {}).get("aktualizacja")
    if isinstance(a, dict) and a.get("sekcje"):
        out.append({"id": "aktualizacja-" + str(a.get("data", "")), "kind": "raport",
                    "title": _raport_tytul(a, "Aktualizacja raportu"),
                    "speak": _raport_mowa(a, "Aktualizacja raportu"), "opcje": []})
    karty = [k for k in ((data or {}).get("karty") or []) if isinstance(k, dict)]
    for i, k in enumerate(karty, 1):
        nag = _clean(k.get("naglowek") or k.get("ref") or k.get("id"))
        parts = [f"Karta {i} z {len(karty)}.", _zdanie(nag)]
        if _clean(k.get("scenariusz")):
            parts.append("Przykład: " + _zdanie(k["scenariusz"]))
        if _clean(k.get("pytanie")):
            parts.append(_zdanie(k["pytanie"]))
        tak, nie = _clean(k.get("tak")) or "Akceptuję", _clean(k.get("nie")) or "Odrzucam"
        parts.append(f"Odpowiedzi. Tak: {_zdanie(tak)} Nie: {_zdanie(nie)}")
        out.append({"id": str(k.get("id") or ""), "kind": "karta", "title": nag, "speak": " ".join(parts),
                    "gdzie": _clean(k.get("zakladka")), "co": _clean(k.get("pytanie")) or nag,
                    "opcje": [{"lit": "A", "opis": tak, "decyzja": "approved"},
                              {"lit": "B", "opis": nie, "decyzja": "rejected"}]})
    cq = [c for c in ((data or {}).get("cqPytania") or []) if isinstance(c, dict) and c.get("id")]
    for i, c in enumerate(cq, 1):
        tekst = _clean(c.get("tekst"))
        nag = _clean(c.get("naglowek")) or (_SENT.split(tekst)[0] if tekst else c["id"])
        op = dog_opcje(c.get("tekst"))
        prz = przyklad(tekst)
        parts = [f"Pytanie {i} z {len(cq)}" + (f", {c['projekt']}" if c.get("projekt") else "") + ".",
                 _zdanie(nag)]
        if prz and prz not in nag:
            parts.append("Przykład: " + _zdanie(prz))
        if op:
            parts.append(_opcje_mowa(op))
        elif _TAK_NIE.search(tekst + " " + nag):
            parts.append("Odpowiedz tak albo nie.")
        else:
            parts.append("Bez wariantów, odpowiedź własnymi słowami.")
        temat = _temat(tekst)
        out.append({"id": c["id"], "kind": "cq", "title": nag, "speak": " ".join(parts),
                    "gdzie": " \u00b7 ".join(x for x in (_clean(c.get("zakladka")), temat) if x),
                    "co": _ZALECAM.sub("", nag),
                    "opcje": [{"lit": o["lit"], "opis": o["opis"], "krotki": o["krotki"],
                               "polecane": o["polecane"]} for o in op]})
    for x in out:
        x["speak"] = _mowa(x["speak"])
    return [x for x in out if x["speak"]]


# ── fetch + cache ──────────────────────────────────────────────────────────────────────────────
def _today() -> str:
    return datetime.date.today().isoformat()


def _fetch() -> dict:
    api = _kmyl_api()
    if not api:
        raise RuntimeError("no kmyl_api.py (set CZYTAJ_KMYL_API)")
    p = subprocess.run([sys.executable or "python3", api, "getPoranek", json.dumps([_today()])],
                       capture_output=True, text=True, timeout=FETCH_TIMEOUT_S)
    if p.returncode != 0:
        raise RuntimeError(f"getPoranek rc={p.returncode} {p.stderr.strip()[-200:]}")
    d = json.loads(p.stdout)
    if not isinstance(d, dict) or "raport" not in d:
        raise RuntimeError("getPoranek: answer without raport")
    return d


def load(refresh: bool = False, now: "float | None" = None) -> "tuple[dict, str]":
    """(data, state): state = fresh (fetched now) | cached (within TTL) | stale (fetch failed, last
    good copy) | none (no copy, fetch failed). One fetch at a time."""
    now = time.time() if now is None else now
    p = cache_path()
    with _lock:
        try:
            age = now - os.path.getmtime(p)
        except OSError:
            age = None
        if age is not None and age < SZTAB_TTL_S and not refresh:
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f), "cached"
            except (OSError, ValueError):
                pass
        try:
            d = _fetch()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, p)
            return d, "fresh"
        except Exception as e:
            try:
                from _speak import _log
                _log("SZTAB", "fetch-fail", repr(e)[:300])
            except Exception:
                pass
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f), "stale"
            except (OSError, ValueError):
                return {}, "none"


def head(text: str, limit: int = PREVIEW_CHARS) -> str:
    t = _clean(text)
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return t


def preview(lst: "list[dict]", n: int, state: str = "") -> dict:
    """The keyboard card's shape (readback_preview) for item n (1 = first): older = the NEXT item
    (n+1), newer = the previous one (n-1), so the card's swipe moves along the list the same way."""
    if not lst:
        return {"n": 0, "count": 0, "text": "", "older": "", "newer": "", "writing": False,
                "src": "sztab", "state": state}
    n = max(1, min(int(n), len(lst)))
    h = lambda k: head(lst[k - 1]["title"]) if 1 <= k <= len(lst) else ""
    it = lst[n - 1]
    return {"n": n, "count": len(lst), "text": h(n), "older": h(n + 1), "newer": h(n - 1), "writing": False,
            "src": "sztab", "state": state, "id": it["id"], "kind": it["kind"],
            "opcje": [{"lit": o["lit"], "krotki": o.get("krotki") or head(o["opis"], OPCJA_ZNAKI),
                       "polecane": bool(o.get("polecane"))} for o in it["opcje"]]}


def listing(lst: "list[dict]", state: str = "") -> dict:
    """The Android Auto folder (GET /list?src=sztab): one row per item, n from 1, in reading order."""
    return {"src": "sztab", "state": state, "count": len(lst),
            "items": [{"n": i, "id": it["id"], "kind": it["kind"], "title": head(etykieta(it), 120)}
                      for i, it in enumerate(lst, 1)]}
