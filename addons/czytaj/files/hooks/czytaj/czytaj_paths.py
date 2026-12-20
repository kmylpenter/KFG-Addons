#!/usr/bin/env python3
"""Single source of truth for czytaj runtime paths, the Piper install layout, the
synth config defaults, and the per-project key.

WHY THIS EXISTS (SSOT audit 2026-06-15, findings S1–S5): every czytaj executable used
to re-declare these as literals — FLAG_DIR in 7 places, RUN_DIR hardcoded in 3, the
sha1 project key derived in 3 files across two languages, the piper-home resolver
copy-pasted 3×, the voice/rate/length defaults duplicated server↔stream — all kept
aligned by hand-maintained "MUST match X" comments. The RUN_DIR copy is the value whose
earlier divergence split the daemon and made synth ALWAYS cold (~3–7 s). Centralising the
VALUES here makes that whole class of drift structurally impossible.

Values are exported as STRINGS on purpose: a str works with os.path.*, open(), subprocess
AND Path(str), so the str-based callers (_speak.py, volume_watcher.py) import them as
drop-in replacements with zero usage change, while the Path-based callers (piper_server.py,
piper_stream.py) wrap the few they use Path-API on in Path(...) locally. The shell side has
its own single source (czytaj-env.sh); a canary in czytaj_selftest.py pins the cross-language
sha1 key so the two never drift.

Only stdlib; safe to import from any czytaj hook.
"""
from __future__ import annotations

import hashlib
import json
import os

# ── Base dirs ───────────────────────────────────────────────────────────────
CLAUDE_DIR = os.path.expanduser("~/.claude")


def _claude(name: str) -> str:
    return os.path.join(CLAUDE_DIR, name)


# ── Termux / Android shared-storage layout (M6/M16/M17, audit 2026-06-15) ───────
# These absolute paths are used by termux-media-player and the keyboard app, both OUTSIDE
# PRoot; PRoot's ~ does NOT map to them, so they can't be ~-expanded and were duplicated as
# literals across 4 files. One source here ends that drift.
TERMUX_HOME = "/data/data/com.termux/files/home"
TERMUX_PREFIX = "/data/data/com.termux/files/usr"
# Shared-storage flags dir the keyboard app (a separate Android uid) and czytaj (PRoot) both
# reach. ~/storage/downloads/Termux-flags symlinks here — same physical dir (verified).
TERMUX_FLAGS_DIR = os.environ.get(
    "CZYTAJ_TERMUX_FLAGS_DIR", "/storage/emulated/0/Download/Termux-flags")


def first_writable_dir(candidates, probe: bool = False) -> str:
    """First dir in `candidates` that can be created (and, with probe=True, actually written
    to). Returns "" if none succeeds. Callers staging audio for termux-media-player MUST treat
    "" as 'no Android-readable dir' and NOT fall back to a PRoot tempdir — the player can't see
    PRoot paths (ENOENT -> silent TTS, the F11 bug)."""
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            if probe:
                wt = os.path.join(d, ".wtest")
                with open(wt, "w") as fh:
                    fh.write("x")
                os.remove(wt)
            return d
        except OSError:
            continue
    return ""


# Candidate dirs (first writable wins) for the two Termux-readable audio scratch areas that
# were near-duplicate try-each-dir loops in piper_stream (_audio_scratch_dir, write-probed)
# and _speak (_readback_cache_base). Keep the order in sync with those resolvers.
AUDIO_SCRATCH_DIRS = (os.path.join(TERMUX_HOME, ".cache", "czytaj"),
                      os.path.join(TERMUX_PREFIX, "tmp"))
READBACK_CACHE_DIRS = (os.path.join(TERMUX_HOME, ".cache", "czytaj", "readback"),
                       os.path.join(TERMUX_PREFIX, "tmp", "czytaj-readback"))


# ── Per-project reading-mode flags (F1/F15: per-project, was a global flag) ──
FLAG_DIR = _claude("czytaj-flags")            # dir of <sha1(realpath)>.flag

# ── Shared runtime state (~/.claude/czytaj-*) ───────────────────────────────
STATE_FILE = _claude("czytaj-state.json")
SPEAK_LOCK = _claude("czytaj-speak.lock")
LOG_FILE = _claude("czytaj.log")
PAUSE_FLAG = _claude("czytaj-pause.flag")
ADB_FLAG = _claude("czytaj-adb.flag")
SHIZUKU_FLAG = _claude("czytaj-shizuku.flag")
SCREEN_CACHE = _claude("czytaj-screen.cache")
ACTIVE_SESSION_FILE = _claude("czytaj-active-session.txt")
SPOKEN_LEDGER = _claude("czytaj-spoken-ledger.json")
LAST_FOLDER_FILE = _claude("czytaj-last-folder.txt")
MIC_CACHE = _claude("czytaj-mic.cache")
MEDIA_CACHE = _claude("czytaj-media.cache")
VOL_CACHE = _claude("czytaj-vol.cache")
WATCHER_LOCK = _claude("czytaj-volume-watcher.lock")

# Cross-process play/pause/heartbeat markers (written by one process, read by another —
# these MUST be one value or a writer and reader silently disagree).
PREHEAT_MARKER = _claude("czytaj-preheat.ts")
KEYPAUSE_STATE = _claude("czytaj-keypause.state")
PLAYING_MARKER = _claude("czytaj-playing.flag")
AUDIO_START_STAMP = _claude("czytaj-audio-start.ts")   # mtime = the last AUDIO-START (keyboard press dot)
AUDIO_GAP_STAMP = _claude("czytaj-audio-gap.ts")       # mtime = a chunk ended and the next is coming (dot)
CHANNEL_FILE = _claude("czytaj-channel")

# ── In-turn audio-client kill patterns (M13 — was triplicated: toggle.sh/user-prompt-submit.sh/_speak.py) ─
# The short-lived playback clients pkill'd on a new turn / teardown. NEVER piper_server/piper-daemon
# (the warm daemon must survive — keepwarm). Mirrored by czytaj-env.sh's CZYTAJ_AUDIO_CLIENT_PATS
# bash array; czytaj_selftest pins shell == python. F21: piper_stream anchored to its python invocation.
AUDIO_CLIENT_PATS = ("termux-tts-speak", "termux-media-player", "paplay", r"python.*piper_stream\.py")

# ── Piper daemon run dir (S2 — the daemon-split landmine; ONE definition now) ─
# FIXED path (was XDG_RUNTIME_DIR/TMPDIR-derived): those env vars DIFFER across czytaj
# processes, so each computed a DIFFERENT dir → separate daemons that never shared the
# socket → synth ALWAYS cold (~3–7 s) + zombies. A stable HOME path makes every process
# (watcher, Stop hook, precache, piper_stream) share ONE warm daemon. czytaj-env.sh mirrors
# this for the shell side; czytaj_selftest.py asserts they agree.
RUN_DIR = os.path.expanduser("~/.cache/czytaj/piper-server")
# The socket lives apart, on a SHORT path (2026-11-04): PRoot binds it at <rootfs><path> on the
# host, and past the 108-byte AF_UNIX limit (HOME's was 121) the socket is private to one PRoot
# instance — each tmux window is one, so the other windows saw "alive but unreachable" and kept
# respawning the server (cold synth, long silences between chunks). Keyed by HOME so a selftest
# sandbox HOME never meets the live server; no /tmp (raw Termux) keeps the old place.
SOCKET_PATH = (f"/tmp/czytaj-{hashlib.sha1(os.path.expanduser('~').encode()).hexdigest()[:8]}/s.sock"
               if os.path.isdir("/tmp") else os.path.join(RUN_DIR, "server.sock"))
PID_FILE = os.path.join(RUN_DIR, "server.pid")
SERVER_LOCK = os.path.join(RUN_DIR, "server.lock")

# ── User settings — the Voice Keyboard's "Czytanie" tab, via the watcher bridge (2026-10-06) ──
SETTINGS_FILE = _claude("czytaj-settings.json")
SETTINGS_DEFAULTS = {
    "voice": "pl_PL-gosia-medium",
    "speed": round(1 / 0.6, 4),   # 0.6 length_scale = the tempo czytaj always had
    "keys": True,                  # volume keys drive czytaj (while /czytaj is ON)
    "swap": False,                 # swap Vol+ (read/scrub) and Vol- (pause)
    "scrub_s": 5.0,                # presses this close together scrub one message further back
}


def length_scale_for(speed: float) -> str:
    """Piper length_scale (str, env passthrough) for a playback speed multiplier."""
    return f"{1 / float(speed):.3f}"


def load_settings(path: str = "") -> dict:
    d = dict(SETTINGS_DEFAULTS)
    try:
        with open(path or SETTINGS_FILE) as f:
            d.update({k: v for k, v in json.load(f).items() if k in SETTINGS_DEFAULTS})
    except (OSError, ValueError, AttributeError):
        pass
    return d


def save_settings(changes: dict, path: str = "") -> dict:
    """Merge validated `changes` into the settings file (atomic) and return the result.
    Unknown voices are ignored (a name is a file under PIPER_VOICES, never a path)."""
    d = load_settings(path)
    v = changes.get("voice")
    if isinstance(v, str) and os.path.basename(v) == v and v.startswith("pl_PL-"):
        d["voice"] = v
    for k, lo, hi in (("speed", 0.8, 3.0), ("scrub_s", 1.0, 30.0)):
        try:
            d[k] = min(hi, max(lo, float(changes[k])))
        except (KeyError, TypeError, ValueError):
            pass
    for k in ("keys", "swap"):
        if isinstance(changes.get(k), bool):
            d[k] = changes[k]
    tmp = (path or SETTINGS_FILE) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path or SETTINGS_FILE)
    return d


# ── Synth config defaults (S5 — were duplicated server↔stream) ──────────────
# Env still wins (tests/overrides); otherwise the user's settings. Read at import: every synth
# process is short-lived and the warm daemon is restarted by the bridge when they change.
_SETTINGS = load_settings()
PIPER_VOICE = os.environ.get("PIPER_VOICE") or _SETTINGS["voice"]

# ── Wilga (2026-12-05): a second engine, chosen by the voice name ──────────────────────────────
# Voices "pl_PL-wilga_<name>" go to wilga_daemon.py (same line protocol as piper-daemon, 24 kHz)
# instead of piper. The "pl_PL-" prefix keeps save_settings' check and the keyboard's label
# ("Wilga Marta") working unchanged. Installed next to the piper voices: <piper-tts>/wilga/
# {venv, pl/model.onnx + config.json}; listed only when both exist.
WILGA_PREFIX = "pl_PL-wilga_"
WILGA_VOICE_NAMES = ("dorota", "marta", "zosia", "nela", "tomasz", "kuba", "jerzy")
WILGA_SAMPLE_RATE = 24000


def is_wilga(voice: str) -> bool:
    return voice.startswith(WILGA_PREFIX) and voice[len(WILGA_PREFIX):] in WILGA_VOICE_NAMES


try:
    PIPER_SAMPLE_RATE = int(os.environ.get("PIPER_SAMPLE_RATE")
                            or (WILGA_SAMPLE_RATE if is_wilga(PIPER_VOICE) else 22050))
except ValueError:
    PIPER_SAMPLE_RATE = 22050
PIPER_LENGTH_SCALE = os.environ.get("PIPER_LENGTH_SCALE") or length_scale_for(_SETTINGS["speed"])
VOICE_TYPER_STALE_S = 3.0  # keyboard heartbeats ≤1s; ignore a flag older than this (crashed)


# ── Piper install layout (S4 — resolver was copy-pasted 3×) ─────────────────
def resolve_piper_home() -> str:
    """Locate the piper-tts install. Order: $PIPER_HOME, then ~/piper-tts, then the old
    Termux home (piper may have been built under /data/data/com.termux/files/home before a
    native/PRoot switch moved HOME to /root). First layout that contains the binary wins."""
    env = os.environ.get("PIPER_HOME")
    if env:
        return env
    for home in (os.path.expanduser("~/piper-tts"),
                 os.path.join(TERMUX_HOME, "piper-tts")):
        if os.path.isfile(os.path.join(home, "piper1-gpl", "libpiper", "piper")):
            return home
    return os.path.expanduser("~/piper-tts")


PIPER_HOME = resolve_piper_home()
PIPER_BIN = os.path.join(PIPER_HOME, "piper1-gpl", "libpiper", "piper")
PIPER_DAEMON = os.path.join(PIPER_HOME, "piper1-gpl", "libpiper", "piper-daemon")
PIPER_LIB = os.path.join(PIPER_HOME, "piper1-gpl", "libpiper", "install", "lib")
PIPER_ESPEAK = os.path.join(PIPER_HOME, "piper1-gpl", "libpiper", "install", "espeak-ng-data")
PIPER_VOICES = os.path.join(PIPER_HOME, "voices")
WILGA_HOME = os.path.join(PIPER_HOME, "wilga")
WILGA_PYTHON = os.path.join(WILGA_HOME, "venv", "bin", "python")
WILGA_MODEL_DIR = os.path.join(WILGA_HOME, "pl")
WILGA_DAEMON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wilga_daemon.py")


def wilga_installed() -> bool:
    return (os.path.isfile(WILGA_PYTHON) and os.path.isfile(WILGA_DAEMON)
            and os.path.isfile(os.path.join(WILGA_MODEL_DIR, "model.onnx")))


def available_voices() -> "list[str]":
    """Voices the keyboard's Czytanie tab offers: piper .onnx files, then Wilga's when installed."""
    try:
        piper = sorted(f[:-5] for f in os.listdir(PIPER_VOICES) if f.endswith(".onnx"))
    except OSError:
        piper = []
    return piper + ([WILGA_PREFIX + n for n in WILGA_VOICE_NAMES] if wilga_installed() else [])


# ── A voice per window (Kamil 2026-12-20: "each open window can have a different voice") ─────
# Wilga's one model speaks all seven voices, picked per request — so a window's voice costs no
# memory and no restart. Each project (Claude Code's ~/.claude/projects/<dir>) gets a free Wilga
# voice the first time it is read and keeps it (WINDOW_VOICES_FILE: {"UtilityHub": "kuba", …},
# edit it to choose). Only while the chosen voice is a Wilga one; Sztab / Messenger / Trener and
# anything without a window keep the chosen voice. The read-back cache is per session, so a
# window's cached wavs are already its own voice.
WINDOW_VOICES_FILE = _claude("czytaj-window-voices.json")
WINDOW_VOICE_ORDER = ("tomasz", "marta", "kuba", "zosia", "jerzy", "dorota", "nela")
PROJECTS_DIR = _claude("projects")


def project_of(transcript: str) -> str:
    """~/.claude/projects/-root-projekty-UtilityHub/<id>.jsonl → "UtilityHub"; a bare session file
    name ("<id>.jsonl", czytaj's CZYTAJ_TID) is looked up there; unknown → ""."""
    if not transcript:
        return ""
    if os.sep not in transcript:
        if not transcript.endswith(".jsonl"):
            return ""
        import glob
        hits = glob.glob(os.path.join(PROJECTS_DIR, "*", transcript))
        if not hits:
            return ""
        transcript = hits[0]
    d = os.path.basename(os.path.dirname(transcript))
    if not d:
        return ""
    return d.rsplit("-projekty-", 1)[-1] if "-projekty-" in d else d.strip("-") or d


def pick_window_voice(assigned: "dict[str, str]", base: str) -> str:
    """The next voice for a new window: the chosen one first, then the others in
    [WINDOW_VOICE_ORDER] not taken yet; all taken → round again."""
    order = [base] + [v for v in WINDOW_VOICE_ORDER if v != base]
    used = set(assigned.values())
    free = [v for v in order if v not in used]
    return free[0] if free else order[len(assigned) % len(order)]


def window_voice(transcript: str, voices_file: str = "") -> str:
    """The full voice name ("pl_PL-wilga_kuba") a window's messages are read in, "" = the chosen
    voice (not a Wilga voice chosen, no window, any error). Assigns and saves a new window's."""
    try:
        chosen = load_settings()["voice"]
        if not is_wilga(chosen):
            return ""
        proj = project_of(transcript)
        if not proj:
            return ""
        path = voices_file or WINDOW_VOICES_FILE
        import fcntl
        with open(path + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            m = _read_window_voices(path)
            v = m.get(proj)
            if not v:
                v = m[proj] = pick_window_voice(m, chosen[len(WILGA_PREFIX):])
                _save_window_voices(path, m)
        return WILGA_PREFIX + v
    except Exception:
        return ""


def _read_window_voices(path: str) -> "dict[str, str]":
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        return {k: v for k, v in m.items() if isinstance(v, str) and v in WILGA_VOICE_NAMES} \
            if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_window_voices(path: str, m: "dict[str, str]") -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def window_voices(voices_file: str = "") -> "dict[str, str]":
    """Every window (project) that has a voice → its short voice name ("kuba"); for the
    keyboard's Czytanie tab."""
    return _read_window_voices(voices_file or WINDOW_VOICES_FILE)


def change_window_voice(proj: str, voice: str, voices_file: str = "") -> bool:
    """Give an already registered window another voice (short name). Refused (False) when the
    window is not registered, the voice is not Wilga's or another window already has it."""
    if voice.startswith(WILGA_PREFIX):
        voice = voice[len(WILGA_PREFIX):]
    if voice not in WILGA_VOICE_NAMES:
        return False
    path = voices_file or WINDOW_VOICES_FILE
    try:
        import fcntl
        with open(path + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            m = _read_window_voices(path)
            if proj not in m or any(v == voice and k != proj for k, v in m.items()):
                return False
            if m[proj] != voice:
                m[proj] = voice
                _save_window_voices(path, m)
        return True
    except Exception:
        return False


def wilga_cmd(voice: str = "", once: str = "") -> "list[str]":
    """wilga_daemon.py for `voice` at the current tempo (PIPER_LENGTH_SCALE = 1/speed, so an env
    override reaches Wilga too); `once` = one-shot output path instead of the daemon loop."""
    v = voice or PIPER_VOICE
    cmd = [WILGA_PYTHON, WILGA_DAEMON, "--voice", v[len(WILGA_PREFIX):],
           "--speed", f"{1 / float(PIPER_LENGTH_SCALE):.4f}", "--model-dir", WILGA_MODEL_DIR]
    return cmd + (["--once", once] if once else [])


def resolve_voice_typer_flag() -> str:
    """Voice Typer (a separate Android uid) writes its recording flag under the shared
    Termux-flags dir. Prefer the canonical absolute base (TERMUX_FLAGS_DIR — the path the
    writer uses); on native PRoot HOME is /root and ~/storage does NOT exist, so also try the
    home-relative twins (same physical dir via the storage symlink, verified). First whose
    parent dir exists wins. Without this, is_recording() returned False on native PRoot and
    dictation could never interrupt TTS."""
    name = "voice-typer-recording.flag"
    rel = "storage/downloads/Termux-flags/" + name
    candidates = (os.path.join(TERMUX_FLAGS_DIR, name),
                  os.path.join(os.path.expanduser("~"), rel),
                  os.path.join(TERMUX_HOME, rel))
    for cand in candidates:
        if os.path.isdir(os.path.dirname(cand)):
            return cand
    return os.path.expanduser("~/" + rel)


VOICE_TYPER_FLAG = resolve_voice_typer_flag()


# ── Per-project key (S3 — sha1 of realpath; was derived in 3 files, 2 languages) ─
def project_dir(cwd: str = "") -> str:
    """The ONE canonical project dir for the per-project key (F1/F5). Order:
    $CLAUDE_PROJECT_DIR (stable even after `cd` into a subdir) → the hook's data['cwd'] →
    os.getcwd(). czytaj-env.sh resolves the SAME source (${CLAUDE_PROJECT_DIR:-$PWD})."""
    return os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd()


def project_key(cwd: str = "") -> str:
    """sha1 of the project dir's realpath. MUST equal czytaj-env.sh's czytaj_project_key:
        printf '%s' "$(realpath "${CLAUDE_PROJECT_DIR:-$PWD}")" | sha1sum
    (printf '%s' — NOT echo, whose trailing newline would change the hash). Pinned by the
    canary in czytaj_selftest.py."""
    d = os.path.realpath(project_dir(cwd))
    return hashlib.sha1(d.encode("utf-8")).hexdigest()


def project_flag(cwd: str = "") -> str:
    """Per-project reading-mode flag path."""
    return os.path.join(FLAG_DIR, project_key(cwd) + ".flag")


if __name__ == "__main__":
    # CLI for the shell canary + manual inspection: `python3 czytaj_paths.py key [DIR]`
    import sys
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "key":
        # Hash the realpath of the LITERAL dir arg (matches czytaj-env.sh's
        # czytaj_project_key), bypassing project_dir's env resolution so the shell
        # canary compares the ALGORITHM, not whichever env happens to be set.
        d = sys.argv[2] if len(sys.argv) > 2 else project_dir("")
        print(hashlib.sha1(os.path.realpath(d).encode("utf-8")).hexdigest())
    elif arg == "run_dir":
        print(RUN_DIR)
    elif arg == "flag_dir":
        print(FLAG_DIR)
    else:
        print(f"PIPER_HOME={PIPER_HOME}")
        print(f"RUN_DIR={RUN_DIR}")
        print(f"FLAG_DIR={FLAG_DIR}")
        print(f"PIPER_VOICE={PIPER_VOICE} rate={PIPER_SAMPLE_RATE} length={PIPER_LENGTH_SCALE}")
