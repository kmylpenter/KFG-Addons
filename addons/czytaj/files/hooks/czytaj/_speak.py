"""Shared speak logic for czytaj hooks.

State file tracks the last spoken assistant message uuid and the exact text
already spoken from it, so successive hooks (PreToolUse → ... → Stop) only
read the new suffix instead of repeating earlier content.
"""
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from czytaj_paths import (  # noqa: E402  — SSOT for paths/config/key (audit 2026-06-15)
    FLAG_DIR, STATE_FILE, SPEAK_LOCK, LOG_FILE, PAUSE_FLAG, ADB_FLAG, SHIZUKU_FLAG,
    SCREEN_CACHE, ACTIVE_SESSION_FILE, SPOKEN_LEDGER, LAST_FOLDER_FILE,
    MIC_CACHE, MEDIA_CACHE, VOL_CACHE, PIPER_BIN, VOICE_TYPER_FLAG, VOICE_TYPER_STALE_S,
    TERMUX_HOME, TERMUX_PREFIX, TERMUX_FLAGS_DIR, READBACK_CACHE_DIRS, first_writable_dir,
    AUDIO_CLIENT_PATS, load_settings, length_scale_for, window_voice,
    project_dir as _project_dir, project_flag as _project_flag,
)
# FLAG_DIR holds per-project flags: <sha1(realpath)>.flag (F15: legacy global flag removed).
PAUSE_DEFAULT_S = 60.0
SCREEN_CACHE_TTL_S = 5.0
PROBE_CACHE_TTL_S = 5.0  # mic + media probes
# Multi-pane coordination: UPS hook writes the active session's transcript ID to
# ACTIVE_SESSION_FILE (from czytaj_paths); Stop hook reads it and SKIPS if its own
# transcript doesn't match. Prevents the X4 bug (4 panes all read aloud at once).
ACTIVE_SESSION_TTL_S = 300.0

# Focused-window flag written by the Voice Typer switch key (see the keyboard
# contract). One line = the PRoot cwd of the window the user just switched TO,
# e.g. /root/projekty/KFG-Addons. VolumeUp/read-back targets THIS window — the one
# actually on screen — instead of the last-prompted session. Same shared dir as the
# mic flag so both the keyboard app and czytaj (PRoot) can reach it. Falls back
# cleanly to the old behaviour while the keyboard side isn't deployed (flag absent).
ACTIVE_WINDOW_FLAG = os.environ.get(
    "CZYTAJ_ACTIVE_WINDOW_FLAG",
    os.path.join(TERMUX_FLAGS_DIR, "czytaj-active-window.flag"),
)
# Cross-window TTS arbitration (the "X4" bug: N open Claude windows each read the
# same reply, N times). A content-hash ledger guarantees a message is spoken at
# most ONCE across all panes; a shared last-folder file drives the spoken
# project-name announcement ("Utility. <tekst>") so the user knows which window.
SPOKEN_LEDGER_TTL_S = 45.0      # sliding window; refreshed on every repeat attempt
FOLDER_REANNOUNCE_S = 30.0      # re-say the folder name after this much channel idle


def _log(*parts: object) -> None:
    """Append timestamped event line to ~/.claude/czytaj.log. Never raises."""
    try:
        with open(LOG_FILE, "a") as f:
            ts = time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"
            f.write(f"{ts} pid={os.getpid()} {' '.join(str(p) for p in parts)}\n")
    except OSError:
        pass
SILENT_WAV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "silent.wav")
PIPER_STREAM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "piper_stream.py")
# PIPER_BIN, VOICE_TYPER_FLAG, VOICE_TYPER_STALE_S come from czytaj_paths (imported above).
MAX_SPOKEN_TEXT_BYTES = 16384


def preheat_audio() -> None:
    """No-op: paplay (PulseAudio) handles its own routing reliably on Termux,
    and the old termux-media-player based preheat blocked the hook timeout
    chain. Audio focus issues during phone calls are now handled by Android."""
    return


# _project_dir / _project_flag come from czytaj_paths (imported above as aliases) — the
# per-project sha1 key now has ONE canonical derivation shared with czytaj-env.sh (S3).
def is_active(cwd: str = "") -> bool:
    """Reading mode is PER-PROJECT (was global, which made one /czytaj read in
    every open window). No legacy global fallback — that would re-introduce the
    bug — so after this update each project needs /czytaj run once."""
    return os.path.isfile(_project_flag(cwd))


def _transcript_id(transcript_path: str) -> str:
    """Stable identifier for a Claude session — the transcript jsonl basename."""
    if not transcript_path:
        return ""
    return os.path.basename(transcript_path)


def mark_active_session(transcript_path: str) -> None:
    """UPS hook calls this when a user prompt arrives in this session. Writes
    transcript_id + timestamp so only THIS pane will speak the resulting reply.
    Multi-pane fix (X4): without this gate, every Claude pane's Stop hook
    fires on its own transcript and they overlap audibly."""
    tid = _transcript_id(transcript_path)
    if not tid:
        return
    try:
        tmp = ACTIVE_SESSION_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{tid}\n{time.time():.3f}\n")
        os.replace(tmp, ACTIVE_SESSION_FILE)
        os.chmod(ACTIVE_SESSION_FILE, 0o600)
    except OSError:
        pass


def is_active_session(transcript_path: str) -> bool:
    """True iff this session is the one that most recently received a user
    prompt (within ACTIVE_SESSION_TTL_S). When False, Stop hook should SKIP —
    a different pane is the active one and will read aloud for the user.

    Fail open: if the active-session file is missing or unparseable, treat
    every session as active (preserves single-pane behaviour for users who
    never run multiple Claude instances)."""
    tid = _transcript_id(transcript_path)
    if not tid:
        return True
    try:
        with open(ACTIVE_SESSION_FILE) as f:
            lines = f.read().splitlines()
    except OSError:
        return True
    if len(lines) < 2:
        return True
    active_tid = lines[0].strip()
    try:
        marked_at = float(lines[1].strip())
    except ValueError:
        return True
    if time.time() - marked_at > ACTIVE_SESSION_TTL_S:
        return True
    return tid == active_tid


def is_recording() -> bool:
    """True while the Voice Typer keyboard is dictating. Per the integration
    contract the keyboard writes the current epoch (seconds) to VOICE_TYPER_FLAG
    and refreshes it every ≤1s; we honour the flag as live only within
    VOICE_TYPER_STALE_S so a crashed keyboard's stale flag can't mute TTS forever
    (it self-heals by unlinking). An empty/legacy flag (presence-only, no heartbeat)
    is honoured by presence; a present-but-unparseable flag fails safe to recording."""
    try:
        with open(VOICE_TYPER_FLAG) as f:
            content = f.read().strip()
    except OSError:
        return False  # no flag → not recording
    if not content:
        return True   # legacy presence-only flag (keyboard deletes it on stop)
    try:
        ts = float(content)
    except ValueError:
        return True   # present but odd → fail safe to "recording" (pause TTS)
    if time.time() - ts > VOICE_TYPER_STALE_S:
        try:
            os.unlink(VOICE_TYPER_FLAG)  # stale heartbeat → keyboard died → self-heal
        except OSError:
            pass
        return False
    return True


def is_in_call() -> bool:
    """Termux can't read call_state without root — termux-telephony-deviceinfo
    omits it, dumpsys is blocked. Stub returns False; we rely on Android's
    own audio focus management to mute paplay during calls."""
    return False


def is_paused_by_user() -> bool:
    """User-toggled mute flag — the only mechanism that reliably suppresses
    TTS on Android 16. The flag's content is the epoch second at which the
    pause expires (empty = indefinite). Set via the /pauza command or
    `touch ~/.claude/czytaj-pause.flag`."""
    try:
        with open(PAUSE_FLAG, "r") as f:
            content = f.read().strip()
    except OSError:
        return False
    if not content:
        return True
    try:
        expires_at = float(content)
    except ValueError:
        return True
    if time.time() >= expires_at:
        try:
            os.unlink(PAUSE_FLAG)
        except OSError:
            pass
        return False
    return True


def is_device_silenced() -> bool:
    """Skip TTS when the user has muted the music stream specifically.
    Piper plays through the music stream; if music==0 the user wants
    silence regardless of why. Notification stream is intentionally NOT
    consulted — Do-Not-Disturb mode often forces notification=0 while
    media playback is still desired. termux-volume returns a JSON array
    of {stream, volume, max_volume}. ~150 ms call, well under hook
    budget. Returns False on any failure (don't suppress TTS just
    because the probe broke)."""
    try:
        r = subprocess.run(
            ["termux-volume"],
            capture_output=True, text=True, timeout=1.5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False
    if r.returncode != 0:
        return False
    try:
        data = json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError):
        return False
    vols = {item.get("stream"): item.get("volume", -1)
            for item in data if isinstance(item, dict)}
    return vols.get("music", 1) == 0


def _read_screen_cache() -> bool | None:
    """Return cached unlock state if cache file is fresh, else None."""
    try:
        st = os.stat(SCREEN_CACHE)
    except OSError:
        return None
    if time.time() - st.st_mtime > SCREEN_CACHE_TTL_S:
        return None
    try:
        with open(SCREEN_CACHE) as f:
            v = f.read().strip()
    except OSError:
        return None
    if v not in ("0", "1"):
        return None  # F46: torn/empty read → treat as cache-miss (re-probe), NOT locked
    return v == "1"


def _write_screen_cache(unlocked: bool) -> None:
    # F46: atomic tmp+replace so a concurrent _read_screen_cache never sees a
    # truncated/empty file (which would be misread as "locked" → suppress TTS).
    tmp = SCREEN_CACHE + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write("1" if unlocked else "0")
        os.replace(tmp, SCREEN_CACHE)
        os.chmod(SCREEN_CACHE, 0o600)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _shell_cmd_prefix() -> list[str] | None:
    """Return the prefix that runs the next args with shell uid via Shizuku
    (preferred) or Wireless ADB (fallback). Returns None if neither is
    available — callers should fail open."""
    if os.path.isfile(SHIZUKU_FLAG):
        return ["rish", "-c"]
    if os.path.isfile(ADB_FLAG):
        return ["adb", "shell"]
    return None


def _run_shell(shell_cmd: str, timeout_s: float = 2.0) -> tuple[bool, str]:
    """Execute a single shell command via Shizuku/ADB. Returns (ok, stdout).
    ok==False means the helper isn't available or the call errored — caller
    must fail OPEN (don't suppress TTS just because a probe broke)."""
    prefix = _shell_cmd_prefix()
    if prefix is None:
        return False, ""
    if prefix[0] == "rish":
        cmd = prefix + [shell_cmd]
    else:
        # F42: `adb shell` runs ONE string arg in a remote shell — pass the whole
        # command so pipes/quotes in the dumpsys probes survive (shell_cmd.split()
        # shattered them). shell_cmd is always a trusted in-code constant.
        cmd = prefix + [shell_cmd]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False, ""
    if r.returncode != 0:
        return False, r.stdout or ""
    return True, r.stdout


def is_screen_unlocked() -> bool:
    """True iff the user is actively interacting with the device.

    Uses dumpsys power's mWakefulness — most reliable single signal:
      Awake    → user is using device, return True
      Asleep   → screen off / in pocket, return False
      Dozing   → always-on display low-power, return False
      Dreaming → screensaver active, return False

    Earlier attempts at dumpsys window's mDreamingLockscreen/
    mShowingLockscreen were unreliable: on Pixels with Always-On
    Display, mDreamingLockscreen sticks at true for ~minutes after
    waking, blocking TTS during active use. mWakefulness flips
    immediately on touch/wake.

    Requires Shizuku or Wireless ADB. Cached 5s. Fails OPEN — missing
    helper or probe error → return True (don't suppress TTS just
    because the probe broke)."""
    if _shell_cmd_prefix() is None:
        return True
    cached = _read_screen_cache()
    if cached is not None:
        return cached
    ok, out = _run_shell(
        "dumpsys power | grep -m1 mWakefulness=",
        timeout_s=1.2,
    )
    if not ok:
        _write_screen_cache(True)
        return True
    # Decide from a CONFIDENT sleep token only. Under rish-relay contention the grep
    # returns ok=True but with EMPTY/TORN output lacking "Awake" — treating that as
    # locked was the flapping bug (auto-read SKIP "other-audio" for the whole 5s TTL).
    # Honor the docstring's "fail OPEN": only an explicit Asleep/Dozing/Dreaming locks;
    # empty/garbled/Awake → unlocked.
    if any(tok in out for tok in
           ("mWakefulness=Asleep", "mWakefulness=Dozing", "mWakefulness=Dreaming")):
        _write_screen_cache(False)
        return False
    _write_screen_cache(True)
    return True


_IME_PACKAGES_CACHE: tuple[float, frozenset[str] | None] = (0.0, None)  # None = list unknown (F48)


def _enabled_ime_packages() -> frozenset[str] | None:
    """Enabled input-method (keyboard) package names, or None when the list can't
    be determined (no shell helper, or `ime list` failed). Keyboards like Voice
    Typer hold the mic open whenever active — not 'dictating now' — so they're
    excluded from is_mic_recording_global(). F48: return None (not empty) on
    unknown so the caller fails OPEN instead of risking a false mic positive from
    an unexcluded keyboard. Cached 5 minutes."""
    global _IME_PACKAGES_CACHE
    cached_at, cached = _IME_PACKAGES_CACHE
    if cached is not None and time.time() - cached_at < 300.0:
        return cached
    if _shell_cmd_prefix() is None:
        return None
    ok, out = _run_shell("ime list -s", timeout_s=1.2)
    if not ok:
        return cached  # None if never cached → caller fails open
    pkgs = set()
    for line in out.splitlines():
        line = line.strip()
        if "/" in line:
            pkgs.add(line.split("/", 1)[0])
    _IME_PACKAGES_CACHE = (time.time(), frozenset(pkgs))
    return _IME_PACKAGES_CACHE[1]


def is_mic_recording_global() -> bool:
    """True iff any non-IME, non-Termux app currently records the
    microphone (e.g. WhatsApp voice msg, Messenger call, dictaphone).
    IME keyboards (Voice Typer, GBoard voice, etc.) hold the mic open
    persistently — they're filtered out so the addon isn't permanently
    muted whenever a voice-capable keyboard is enabled.

    Probe: dumpsys audio's per-session source client= entries, filtered
    by silenced:false (actively listening). Requires Shizuku or Wireless
    ADB. Fails open. Cached for PROBE_CACHE_TTL_S (5s)."""
    if _shell_cmd_prefix() is None:
        return False
    cache = MIC_CACHE
    try:
        if time.time() - os.stat(cache).st_mtime < PROBE_CACHE_TTL_S:
            return open(cache).read().strip() == "1"
    except OSError:
        pass
    ok, out = _run_shell(
        "dumpsys audio | grep -E 'source client=.*silenced:false.*pack:'",
        timeout_s=1.2,
    )
    recording = False
    if ok and out.strip():
        ime_pkgs = _enabled_ime_packages()
        if ime_pkgs is None:
            return False  # F48: IME list unknown → fail OPEN (don't risk a false positive)
        for line in out.splitlines():
            pkg = ""
            for tok in line.split(" -- "):
                tok = tok.strip()
                if tok.startswith("pack:"):
                    pkg = tok[5:].strip()
                    break
            if not pkg or pkg in ime_pkgs:
                continue
            if pkg.startswith("com.termux") or "piper" in pkg:
                continue
            recording = True
            break
    try:
        with open(cache, "w") as f:
            f.write("1" if recording else "0")
        os.chmod(cache, 0o600)
    except OSError:
        pass
    return recording


def is_external_media_playing() -> bool:
    """True iff a foreign app (WhatsApp, Spotify, Messenger, YouTube...)
    has an active MediaSession in PLAYING state. Finally enables the
    'wait until WhatsApp voice msg finishes' behaviour the user asked
    about in the original audit.

    Requires Shizuku or Wireless ADB. Fails open. Cached for PROBE_CACHE_TTL_S (5s)."""
    if _shell_cmd_prefix() is None:
        return False
    cache = MEDIA_CACHE
    try:
        if time.time() - os.stat(cache).st_mtime < PROBE_CACHE_TTL_S:
            return open(cache).read().strip() == "1"
    except OSError:
        pass
    ok, out = _run_shell(
        "cmd media_session list-sessions",
        timeout_s=1.2,
    )
    playing = False
    if ok and out:
        for line in out.splitlines():
            low = line.lower()
            if "state=playback_state_playing" in low or "state=3" in low:
                if "com.termux" in low or "piper" in low:
                    continue
                playing = True
                break
    try:
        with open(cache, "w") as f:
            f.write("1" if playing else "0")
        os.chmod(cache, 0o600)
    except OSError:
        pass
    return playing


def is_self_already_speaking() -> bool:
    """Is TTS audio currently playing? Checks BOTH backends so the multi-window
    'channel busy' gate (X4 fix) works everywhere:
      - PulseAudio (old Termux-app install): any active sink-input.
      - termux-media-player (native PRoot): `info` reports Status: Playing.
    Returns False on any failure (don't block a turn because a probe broke)."""
    try:
        r = subprocess.run(
            ["pactl", "list", "short", "sink-inputs"],
            capture_output=True, text=True, timeout=1,
        )
        if r.returncode == 0 and any(line.strip() for line in r.stdout.splitlines()):
            return True
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    try:
        r = subprocess.run(
            ["termux-media-player", "info"],
            capture_output=True, text=True, timeout=2,
        )
        if "Playing" in (r.stdout or ""):
            return True
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return False


def is_other_audio_playing(check_self: bool = True) -> bool:
    """Composite skip-decision. Despite the historical name, this answers
    'should I suppress this TTS?'.

    When Shizuku (preferred) or Wireless ADB is configured, we get
    real foreign-app detection — the long-standing 'TTS gada w trakcie
    WhatsApp voicemsg' bug finally goes away. Without those helpers we
    fall back to the user-controlled signals only (pause flag, music
    volume, self-speaking).

    The signals we have, in order of evaluation:
      1. User-controlled pause flag (/pauza command).
      2. Phone screen locked (Shizuku/ADB dumpsys window) — kieszeń case.
      3. Foreign app holds microphone (Shizuku dumpsys audio) — don't
         talk over the user's voice typer recording.
      4. Foreign app actively plays media (Shizuku cmd media_session) —
         don't talk over WhatsApp voice message / Spotify / etc.
      5. Device music-stream muted (termux-volume music==0).
      6. Self-coordination (already streaming via PulseAudio) — only
         consulted when check_self=True. Callers that intend to
         interrupt a still-playing turn (kill_previous=True) MUST pass
         check_self=False, otherwise the new turn would skip itself
         instead of killing the stale one.
    """
    if is_paused_by_user():   # cheap local flag — keep first so /pauza short-circuits the probes
        return True
    # AR1 (parallelized): the four independent signals below are each a separate
    # rish/termux-volume subprocess (~1.2-1.5s). Run SERIALLY they summed to ~5s on the
    # auto-read hot path (the dominant auto-read latency). Run them CONCURRENTLY in a thread
    # pool so the whole group costs ~one probe (~1.2s). Every probe fails OPEN (a thread that
    # errors contributes False), so concurrency can't make us falsely skip — worst case it is
    # no slower than before. Each probe self-caches 5s, so a 2nd Stop within the window is ~0.
    import concurrent.futures
    _probes = (is_screen_locked_probe, is_mic_recording_global,
               is_external_media_playing, is_device_silenced)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(_probes)) as _ex:
            _futs = [_ex.submit(_p) for _p in _probes]
            if any(_f.result() for _f in concurrent.futures.as_completed(_futs)):
                return True
    except Exception:
        # Thread-pool failure must not suppress TTS — fall back to the serial chain.
        if is_screen_locked_probe() or is_mic_recording_global() \
                or is_external_media_playing() or is_device_silenced():
            return True
    if check_self and is_self_already_speaking():
        return True
    return False


def is_screen_locked_probe() -> bool:
    """`not is_screen_unlocked()` as a single callable, so the parallel guard pool can treat
    'screen locked' uniformly with the other 'should-skip' probes (each returns True == skip)."""
    return not is_screen_unlocked()


# Removed: is_mic_busy(). The mic-probe approach was unreliable because
# termux-microphone-record requires RECORD_AUDIO runtime permission; without
# that grant the binary spawns successfully but recording fails silently —
# the probe file stays at 0 bytes and the function returns busy=True forever.
# This produced a steady stream of false-positive SKIP reason=mic-busy events
# (visible in czytaj.log before 2026-04-28). Voice Typer's flag (is_recording)
# is the only reliable recording signal we have, and it's already checked.


def wait_for_recording_grace(timeout_s: float = 0.6, step_s: float = 0.05) -> bool:
    """Poll the recording flag for a short window before speaking.
    Voice Typer writes the flag asynchronously via MediaStore (~hundreds of ms),
    so a hook firing at the exact moment the user starts recording could miss it
    and read aloud during the recording. This polls briefly, returning True as
    soon as the flag appears (caller should then skip TTS)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if is_recording():   # F10: honour heartbeat staleness, not bare presence
            return True
        time.sleep(step_s)
    return False


def load_state() -> dict:
    """Read state with shared lock — safe against concurrent writers."""
    try:
        with open(STATE_FILE, "r") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            except OSError:
                pass
            try:
                data = json.load(f)
                # F47: a valid-but-non-dict payload ([], number) would propagate
                # and crash state.get(...) → nonzero hook exit. Guard like _ledger_claim.
                return data if isinstance(data, dict) else {"last_uuid": "", "spoken_text": ""}
            finally:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    except (OSError, ValueError):
        return {"last_uuid": "", "spoken_text": ""}


def save_state(state: dict) -> None:
    """Write state atomically (tempfile + os.replace) under exclusive lock: a
    reader never sees a torn file. NOTE this is torn-write protection, NOT
    lost-update prevention — the read-modify-write is not one critical section;
    serialization of concurrent PreToolUse + Stop relies on SPEAK_LOCK (F45)."""
    spoken = state.get("spoken_text", "")
    if isinstance(spoken, str) and len(spoken.encode("utf-8")) > MAX_SPOKEN_TEXT_BYTES:
        encoded = spoken.encode("utf-8")[-MAX_SPOKEN_TEXT_BYTES:]
        try:
            spoken = encoded.decode("utf-8", errors="ignore")
        except Exception:
            spoken = spoken[-MAX_SPOKEN_TEXT_BYTES:]
        state = dict(state)
        state["spoken_text"] = spoken
    tmp_path = STATE_FILE + ".tmp"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp_path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with os.fdopen(fd, "w") as f:
                json.dump(state, f)
            fd = -1
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        os.replace(tmp_path, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o600)
        except OSError:
            pass
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# "Already spoken" is kept PER WINDOW (transcript basename) — Kamil 2026-10-24: it was one record
# for all windows, so a read in window B overwrote it and window A's next Stop no longer matched
# and re-read A's whole reply (one reply read 3x in 4 min). Old flat files read as empty.
_STATE_WINDOWS_MAX = 20


def _windows(data: dict) -> dict:
    w = data.get("windows")
    return dict(w) if isinstance(w, dict) else {}


def load_turn_state(tid: str) -> dict:
    st = _windows(load_state()).get(tid)
    return st if isinstance(st, dict) else {"last_uuid": "", "spoken_text": ""}


def save_turn_state(tid: str, uuid: str, spoken: str) -> None:
    """Callers serialize via SPEAK_LOCK (_speak_inner runs under it)."""
    if isinstance(spoken, str) and len(spoken.encode("utf-8")) > MAX_SPOKEN_TEXT_BYTES:
        spoken = spoken.encode("utf-8")[-MAX_SPOKEN_TEXT_BYTES:].decode("utf-8", errors="ignore")
    windows = _windows(load_state())
    windows[tid] = {"last_uuid": uuid, "spoken_text": spoken, "t": time.time()}
    if len(windows) > _STATE_WINDOWS_MAX:   # keep the most recently used windows
        keep = sorted(windows, key=lambda k: windows[k].get("t", 0) if isinstance(windows[k], dict) else 0)
        for k in keep[:-_STATE_WINDOWS_MAX]:
            windows.pop(k, None)
    save_state({"windows": windows})


def reset_state_atomic(transcript_path: str = "") -> None:
    """Used by UserPromptSubmit hook: a new prompt in THIS window clears only its own record
    (atomic replace, so a still-running Stop hook can't read a torn file). No path → clear all.
    Takes SPEAK_LOCK so it can't clobber another window's concurrent save."""
    tid = os.path.basename(transcript_path or "")
    lock_fd = -1
    try:
        lock_fd = os.open(SPEAK_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + 2.0
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break   # best effort: reset anyway rather than block the prompt
                time.sleep(0.05)
    except OSError:
        pass
    try:
        if tid:
            windows = _windows(load_state())
            windows.pop(tid, None)
            save_state({"windows": windows})
        else:
            save_state({"windows": {}})
    finally:
        if lock_fd >= 0:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass


def _parse_current_turn(transcript_path: str) -> tuple[str, str, str]:
    """Single parse pass. Returns (uuid, text, reason).
    reason is one of: 'ok', 'no-transcript', 'no-user-msg', 'all-tool-only'."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return "", "", "no-transcript"
    home_real = os.path.realpath(os.path.expanduser("~/.claude"))
    try:
        path_real = os.path.realpath(transcript_path)
    except OSError:
        return "", "", "no-transcript"
    if not path_real.startswith(home_real + os.sep):
        return "", "", "no-transcript"
    try:
        # F22: errors="replace" so a non-UTF8 byte can't raise UnicodeDecodeError
        # (NOT an OSError) and crash the Stop/PreToolUse hook with a nonzero exit.
        with open(transcript_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return "", "", "no-transcript"

    last_user_idx = -1
    for i, line in enumerate(lines):
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("type") != "user":
            continue
        content = msg.get("message", {}).get("content", [])
        is_tool_result = False
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    is_tool_result = True
                    break
        if not is_tool_result:
            last_user_idx = i

    if last_user_idx < 0:
        return "", "", "no-user-msg"

    texts: list[str] = []
    last_uuid = ""
    for line in lines[last_user_idx + 1:]:
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("type") != "assistant":
            continue
        content = msg.get("message", {}).get("content", [])
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                t = c.get("text", "")
                if t:
                    texts.append(t)
        last_uuid = msg.get("uuid", "") or last_uuid

    if not texts:
        return last_uuid, "", "all-tool-only"
    return last_uuid, "\n".join(texts), "ok"


def current_turn_text(transcript_path: str) -> tuple[str, str]:
    """Return (last_uuid, concatenated_text) from all assistant messages
    that occurred AFTER the most recent user message.

    Anthropic issue #15813: Stop hook is spawned before the assistant
    message line is fsync'd to the transcript jsonl. A naive single read
    sometimes returns empty even though Claude DID emit text. Retry with
    exponential backoff (100ms→200ms→400ms→800ms = 1.5s budget) before
    giving up. Total fits within 10s hook timeout.

    Skip retry when the transcript is genuinely missing or has no user msg
    yet — those won't change by waiting."""
    delays = (0.1, 0.2, 0.4, 0.8)
    uuid = ""
    text = ""
    reason = "ok"
    for attempt in range(len(delays) + 1):
        uuid, text, reason = _parse_current_turn(transcript_path)
        # F41: a tool-only turn (assistant msgs exist but none carry text → uuid set)
        # is TERMINAL, not an fsync race — don't burn the 1.5s backoff. Only retry
        # all-tool-only when uuid=="" (no assistant line fsync'd yet).
        if text or reason in ("no-transcript", "no-user-msg") or (reason == "all-tool-only" and uuid):
            if attempt > 0:
                _log("RETRY", "succeeded-after", attempt, "reason=", reason)
            elif not text:
                _log("EMPTY", "reason=", reason)
            return uuid, text
        if attempt < len(delays):
            time.sleep(delays[attempt])
    _log("RETRY", "exhausted-empty", "reason=", reason)
    return uuid, text


def strip_markdown(text: str) -> str:
    t = text
    # Match fenced code blocks even when they contain single backticks (was a
    # bug: r'```[^`]*```' breaks on inline `code` inside fences).
    t = re.sub(r"```.*?```", " ", t, flags=re.DOTALL)
    t = re.sub(r"```.*$", " ", t, flags=re.DOTALL)  # F26: drop an unterminated/odd fence
    t = re.sub(r"`([^`]+)`", r"\1", t)
    # F28: treat * / ** as emphasis ONLY when not hugging a word char, so
    # arithmetic/globs (a*b*c, 2*3*4, *.py) aren't fused into "abc"/"234".
    t = re.sub(r"(?<!\w)\*\*([^*]+)\*\*(?!\w)", r"\1", t)
    t = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"\1", t)
    t = re.sub(r"^#+\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    # F30: drop horizontal rules, table pipes, and emoji so a reply that is only
    # rules/pipes/emoji doesn't synthesize as noise (the lone "if not speakable"
    # guard let "---" / "| a | b |" / "✅" through).
    t = re.sub(r"(?m)^\s*[-=*_]{3,}\s*$", " ", t)
    t = re.sub(r"\|", " ", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF️←-⇿⌀-⏿]", "", t)
    t = re.sub(r"^\s*[-*]\s+", ". ", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*\d+\.\s+", ". ", t, flags=re.MULTILINE)
    t = re.sub(r"\n{2,}", ". ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


# Longest text spoken in one go. Was 2000 — long replies were cut (Kamil 2026-10-12); piper_stream
# now speaks long text in chunks, so this is only a safety cap (~12 min of speech).
SPEAK_MAX_CHARS = 12000


def _truncate_to_sentence(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind(".")
    if cut > limit // 2:
        return head[: cut + 1]
    return head


def _kill_audio_chain() -> None:
    # F21: anchor piper_stream to its python invocation so the pattern can't also
    # match an editor/grep whose argv contains "piper_stream" (the binaries are
    # specific enough). NEVER matches piper_server — the warm daemon must survive.
    # M13: SSOT — czytaj_paths.AUDIO_CLIENT_PATS (== czytaj-env.sh). ONE pkill, patterns as an ERE
    # alternation (2026-10-10): each pkill scans /proc (~1.1s on PRoot), so the per-pattern loop
    # delayed every Vol+ read-back by ~4.5s before any audio.
    subprocess.run(
        ["pkill", "-9", "-f", "|".join(AUDIO_CLIENT_PATS)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # paplay leaves audio in PulseAudio sink-input buffer that keeps playing
    # for hundreds of ms after pkill. Forcibly drop all sink-inputs so the
    # buffer is flushed.
    try:
        r = subprocess.run(
            ["pactl", "list", "short", "sink-inputs"],
            capture_output=True, text=True, timeout=1,
        )
        for line in r.stdout.splitlines():
            sid = line.split("\t", 1)[0].strip()
            if sid.isdigit():
                subprocess.run(
                    ["pactl", "kill-sink-input", sid],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=1,
                )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass


def _project_label(cwd: str, transcript_path: str) -> str:
    """Human-friendly project name for the spoken folder announcement.
    Prefers the hook-provided cwd basename (exact, dash-safe); falls back to
    decoding the transcript's parent dir (~/.claude/projects/<encoded-cwd>/).
    Returns '' when nothing usable — caller then speaks with no prefix."""
    if cwd:
        base = os.path.basename(cwd.rstrip("/"))
        if base:
            return base
    try:
        parent = os.path.basename(os.path.dirname(transcript_path))
    except Exception:
        parent = ""
    if parent and parent != "projects":
        # F29: the encoded form (-root-projekty-KFG-Addons) can't be reliably
        # un-hyphenated (a separator '-' is indistinguishable from an in-name '-'),
        # so a hyphenated leaf is truncated ("Addons"). This fallback only fires
        # when cwd is absent; the exact, dash-safe cwd branch above is the live
        # path once data['cwd'] is forwarded everywhere (per-project group).
        return parent.rstrip("-").rsplit("-", 1)[-1]
    return ""


def _ledger_claim(content_hash: str) -> bool:
    """Atomically claim a content hash in the cross-window spoken-ledger.
    Returns True if THIS caller may speak (nobody spoke this exact content
    within the sliding TTL), False if another pane/fire already spoke it.

    The timestamp is ALWAYS refreshed to now (even on a suppressed repeat),
    so a burst of N identical reads staggered over time stays suppressed as
    long as each gap is < TTL — this is what kills the X4 duplicate-read bug.

    Fails OPEN (returns True) if the ledger can't be accessed — a broken
    ledger must never silence TTS entirely. Self-contained flock, so it is
    correct even on the rare path where SPEAK_LOCK failed to open."""
    now = time.time()
    try:
        fd = os.open(SPOKEN_LEDGER, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            pass
        raw = b""
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                raw += chunk
        except OSError:
            pass
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except (ValueError, UnicodeDecodeError):
            data = {}
        prev = data.get(content_hash)
        fresh = False
        if prev is not None:
            try:
                fresh = (now - float(prev)) < SPOKEN_LEDGER_TTL_S
            except (TypeError, ValueError):
                fresh = False
        pruned = {h: t for h, t in data.items()
                  if isinstance(t, (int, float)) and (now - t) < SPOKEN_LEDGER_TTL_S}
        pruned[content_hash] = now  # always refresh → sliding window
        # F14: write THEN truncate-to-length (not truncate-first) so a failed write
        # can't leave a guaranteed-empty ledger that silently resets the dedup window.
        try:
            payload = json.dumps(pruned).encode("utf-8")
            os.lseek(fd, 0, 0)
            os.write(fd, payload)
            os.ftruncate(fd, len(payload))
        except OSError:
            pass
        return not fresh
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        except OSError:
            pass


def _maybe_folder_prefix(label: str) -> str:
    """Return 'Label. ' when the reading channel switches project context
    (different folder than last spoken, or after FOLDER_REANNOUNCE_S idle),
    else ''. The last-folder file is shared across panes, so switching to a
    different window re-announces, but a burst of suffixes within one turn
    (PreToolUse → Stop) does not repeat the name."""
    if not label:
        return ""
    now = time.time()
    last_label, last_ts = "", 0.0
    try:
        with open(LAST_FOLDER_FILE) as f:
            lines = f.read().splitlines()
        if lines:
            last_label = lines[0]
        if len(lines) > 1:
            last_ts = float(lines[1])
    except (OSError, ValueError):
        pass
    announce = label != last_label or (now - last_ts) > FOLDER_REANNOUNCE_S
    try:
        tmp = LAST_FOLDER_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(f"{label}\n{now:.3f}\n")
        os.replace(tmp, LAST_FOLDER_FILE)
        os.chmod(LAST_FOLDER_FILE, 0o600)
    except OSError:
        pass
    return f"{label}. " if announce else ""


# --------------------------------------------------------------------------
# Low-volume audible warning. The volume keys (and earlier a test) can drop the
# media stream to ~0, so TTS plays but is inaudible with NO signal to the user
# (this bit us once). When about to speak below the audible floor, buzz the
# device so the user KNOWS something was said. User's choice: vibrate ONLY —
# never change the volume. Threshold tunable via CZYTAJ_MIN_AUDIBLE_VOL.
# --------------------------------------------------------------------------
try:
    MIN_AUDIBLE_VOL = int(os.environ.get("CZYTAJ_MIN_AUDIBLE_VOL", "3") or "3")
except ValueError:
    MIN_AUDIBLE_VOL = 3
_VOL_CACHE = VOL_CACHE
_VOL_CACHE_TTL_S = 5.0


def _music_volume() -> "int | None":
    """Current media (music) stream volume via termux-volume, cached 5s. None if
    unknown (Termux:API missing/erroring) — caller then skips the warning."""
    try:
        if time.time() - os.stat(_VOL_CACHE).st_mtime < _VOL_CACHE_TTL_S:
            return int(open(_VOL_CACHE).read().strip())
    except (OSError, ValueError):
        pass
    try:
        r = subprocess.run(["termux-volume"], capture_output=True, text=True, timeout=3)
        for s in json.loads(r.stdout):
            if s.get("stream") == "music":
                vol = int(s.get("volume", -1))
                try:
                    with open(_VOL_CACHE, "w") as f:
                        f.write(str(vol))
                except OSError:
                    pass
                return vol
    except (subprocess.SubprocessError, FileNotFoundError, OSError,
            ValueError, json.JSONDecodeError):
        return None
    return None


def warn_if_inaudible() -> None:
    """If the media volume is below the audible floor, buzz the device twice so
    the user knows TTS is talking but they can't hear it. Per the user's choice
    this NEVER changes the volume — it only alerts. Best-effort; silent on error."""
    vol = _music_volume()
    if vol is None or vol >= MIN_AUDIBLE_VOL:
        return
    _log("AUDIO", "low-volume warn (vibrate)", "vol=", vol, "floor=", MIN_AUDIBLE_VOL)
    try:
        # ~2s buzz — a short tick is easy to miss while walking/driving (user request).
        subprocess.run(["termux-vibrate", "-d", "2000"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass


def speak_new_text(transcript_path: str, kill_previous: bool, cwd: str = "") -> int:
    caller = "Stop" if kill_previous else "PreToolUse"
    _log("ENTER", caller, "transcript=", os.path.basename(transcript_path or ""))
    if not is_active(cwd):  # F2: key off the hook's project dir, not os.getcwd()
        _log("SKIP", caller, "reason=mode-off")
        return 0
    if is_recording():
        _log("SKIP", caller, "reason=recording")
        return 0
    if is_in_call():
        _log("SKIP", caller, "reason=in-call")
        return 0
    # Multi-window channel arbitration (replaces the old hard
    # not-active-session SKIP, which never caught the real X4 bug: repeated
    # reads of the SAME active transcript). Now:
    #   active pane → priority: may interrupt stale audio (kill_previous as given)
    #   other pane  → may speak ONLY if the channel is free, and never interrupts
    # Cross-window same-message dedup is enforced by the ledger in _speak_inner,
    # so a message is spoken at most once no matter how many panes/fires occur.
    if not is_active_session(transcript_path):
        if is_self_already_speaking():
            _log("SKIP", caller, "reason=channel-busy-nonactive")
            return 0
        kill_previous = False  # a background pane must never cut off the active one
    _t_guard = time.monotonic()
    _other = is_other_audio_playing(check_self=not kill_previous)
    _log("GUARD", caller, f"+{time.monotonic() - _t_guard:.2f}s", "skip" if _other else "pass")  # AR4: time the rish guard chain
    if _other:
        _log("SKIP", caller, "reason=other-audio")
        return 0
    # Global lock — serializes concurrent hook fires (e.g. 5 PreToolUse hooks
    # racing when /petla spawns 5 validators in one message). Without this,
    # all 5 hooks load empty state, all decide to speak, and the same prefix
    # is repeated 5 times.
    try:
        lock_fd = os.open(SPEAK_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        _log("LOCK", caller, "open-fail")
        return _speak_inner(transcript_path, kill_previous, caller, cwd)
    try:
        deadline = time.monotonic() + 2.0
        attempt = 0
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    _log("LOCK", caller, "timeout-give-up")
                    return 0
                attempt += 1
                time.sleep(0.05)
        if attempt:
            _log("LOCK", caller, "acquired-after", attempt, "tries")
        return _speak_inner(transcript_path, kill_previous, caller, cwd)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


def _speak_inner(transcript_path: str, kill_previous: bool, caller: str = "?", cwd: str = "") -> int:

    uuid, full_text = current_turn_text(transcript_path)
    if not full_text.strip():
        _log("SKIP", caller, "reason=empty-turn-text")
        return 0

    tid = os.path.basename(transcript_path or "") or "pane"
    state = load_turn_state(tid)
    already = state.get("spoken_text", "")
    _log("STATE", caller, "uuid=", uuid[:8], "spoken_len=", len(already), "full_len=", len(full_text))
    # Compare by CONTENT, not by UUID. A single turn can emit multiple
    # assistant messages with different UUIDs (think → say → tool → say
    # more); UPS hook resets spoken_text to "" at every new user prompt
    # so cross-turn re-reads are impossible. Within a turn, as long as
    # the latest full_text still starts with what we've already spoken,
    # we read only the suffix.
    if already and full_text.startswith(already):
        new_text = full_text[len(already):]
    else:
        new_text = full_text

    new_text = new_text.strip()
    if not new_text:
        _log("SKIP", caller, "reason=no-new-text")
        return 0

    speakable = strip_markdown(new_text)
    # F30: skip when nothing speakable remains (no letter/digit) — a reply that was
    # only rules/bullets/pipes/punctuation/emoji collapses to "" or ". . ." noise.
    if not speakable or not any(ch.isalnum() for ch in speakable):
        _log("SKIP", caller, "reason=empty-after-strip")
        save_turn_state(tid, uuid, full_text)
        return 0

    speakable = _truncate_to_sentence(speakable, SPEAK_MAX_CHARS)

    if wait_for_recording_grace() or is_in_call() or not is_active(cwd):  # F2: per-project
        return 0

    # Cross-window dedup CLAIM: hash (folder + content) so the same reply can't
    # be read by another pane/fire. Hashing the label too keeps identical text
    # in two different projects distinct. Claim BEFORE playback; on a lost claim
    # still advance local state so this pane won't retry the same suffix.
    label = _project_label(cwd, transcript_path)
    content_hash = hashlib.sha1(
        (label + "\x00" + speakable).encode("utf-8")
    ).hexdigest()
    if not _ledger_claim(content_hash):
        _log("SKIP", caller, "reason=already-spoken-elsewhere", content_hash[:8])
        save_turn_state(tid, uuid, full_text)
        return 0

    # Mark this suffix as "already spoken" BEFORE we kick off playback. If a
    # new user message arrives mid-speech and aborts the player, this suffix
    # is intentionally lost (the new turn is more important than re-reading
    # the previous one — the user can ask again if needed). Without this,
    # interrupted playback caused the same message to be re-spoken next turn.
    save_turn_state(tid, uuid, full_text)

    # Folder announcement: prepend the project name when the reading channel
    # switches context (different folder, or after a pause), so the user hears
    # e.g. "Utility. <tekst>" and knows which window is talking.
    prefix = _maybe_folder_prefix(label)
    audio_text = prefix + speakable if prefix else speakable
    _log("SPEAK", caller, "label=", label or "-", "len=", len(audio_text),
         "first40=", repr(audio_text[:40]))

    # Cross-window QUEUE model: NO global kill here. _kill_audio_chain stops the
    # shared player + pkills piper_stream GLOBALLY, which cut OTHER windows' audio
    # mid-utterance. Within a window the new utterance replaces its own previous via
    # the single Android player's play (latest-wins); across windows piper_stream's
    # _reserve_channel makes a later window WAIT its turn (queue). The new-turn
    # flush (interrupt the previous turn's audio) still lives in the UPS hook.
    warn_if_inaudible()  # buzz if the media volume is too low to hear this
    preheat_audio()

    # Piper is the only supported engine. termux-tts-speak fallback was
    # removed because it hangs on Android 14+ (live test EXIT=124 at 3s)
    # and made every Piper failure look like an addon bug — the user heard
    # silence with no log signal. If Piper is missing, log loudly and bail
    # so install.sh's [!] warnings aren't masked at runtime.
    if not (os.path.isfile(PIPER_BIN) and os.path.isfile(PIPER_STREAM)):
        _log("ENGINE", "missing-piper", "bin=", os.path.isfile(PIPER_BIN),
             "stream=", os.path.isfile(PIPER_STREAM))
        return 0

    # F3/F6: hand the owner-id + priority to piper_stream so it can arbitrate the
    # shared single Android player (active preempts; background yields). Derived
    # from kill_previous: active panes keep kill_previous=True, background=False.
    child_env = dict(os.environ)
    child_env["CZYTAJ_TID"] = os.path.basename(transcript_path or "") or "pane"
    child_env["CZYTAJ_PRIORITY"] = "active" if kill_previous else "background"
    child_env["CZYTAJ_VOICE"] = window_voice(transcript_path)   # this window's own voice (2026-12-20)
    # Populate the read-back cache with THIS auto-read's wav: piper_stream copies the
    # synthesized wav to CZYTAJ_SAVE_WAV (below) so a later VolumeUp on the just-spoken
    # message is an INSTANT cache HIT instead of a ~3-6s re-synth. Key it by the SAME raw
    # last-turn text read-back/precache use (_turn_texts[-1] + _readback_cache_path), so
    # the keys line up. Best-effort: any error just skips the cache populate.
    try:
        _turns = _turn_texts(transcript_path)
        # RG1: only PRE-FILL the read-back cache when the audio we're about to synth
        # EQUALS what a read-back of the last turn would say — i.e. no folder prefix AND
        # the new suffix IS the whole last turn. Otherwise a cache HIT would replay a stray
        # "Label." announcement or a partial multi-bubble span. When this gate skips, the
        # read-back MISS path (speak_text_now save_wav, RC2) still fills the cache faithfully
        # on the first press.
        if _turns and not prefix and new_text.strip() == _turns[-1].strip():
            _save = _readback_cache_path(child_env["CZYTAJ_TID"], _turns[-1])
            if _save:
                os.makedirs(os.path.dirname(_save), exist_ok=True)
                child_env["CZYTAJ_SAVE_WAV"] = _save
    except Exception:
        pass
    try:
        proc = subprocess.Popen(
            [sys.executable or "python3", PIPER_STREAM],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
    except (FileNotFoundError, OSError) as e:
        _log("ENGINE", "spawn-fail", repr(e))
        return 0

    try:
        proc.communicate(input=audio_text.encode("utf-8"), timeout=2)
    except subprocess.TimeoutExpired:
        # Hand-off to piper_stream done; child runs in own session and owns
        # playback lifecycle. Don't kill — would interrupt the audio. F33: close
        # our pipe end so the fd isn't held; the detached child (reparented to
        # init) owns the rest.
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
    except (BrokenPipeError, OSError) as e:
        _log("ENGINE", "stdin-pipe-fail", repr(e))

    return 0


# --------------------------------------------------------------------------
# Manual actions (physical volume keys via volume_watcher.py, and the stop
# skill). These DELIBERATELY bypass the spoken-ledger and active-session gate:
# the user pressed a key NOW, so the action is honoured regardless of dedup or
# whose turn it is. Gating on "czytaj ON" is the caller's job (the watcher).
# --------------------------------------------------------------------------

# Read-back serialization: VolumeUp scrubbing spawns one piper_stream PER press.
# Two of them for the SAME window would run concurrently — synth takes ~1.5s, so a
# rapid second press left the first still synthesizing/playing while the second
# started too, and the two fought over the single Android player (you heard a
# fragment of one read, then it was overwritten by the other). _reserve_channel
# deliberately does NOT serialize same-owner reads (auto-speak wants latest-wins),
# so read-back must interrupt its OWN previous child itself. Tracked by pid and
# killed targeted — NO global pkill, so other reading windows stay untouched.
_readback_proc: "subprocess.Popen | None" = None


def _stop_previous_readback(stop_player: bool = True) -> None:
    """Terminate the piper_stream started by the PREVIOUS VolumeUp read-back so a
    fast second press doesn't leave two synth/playback processes racing on the
    shared player. Targets only OUR last read-back child (its process group, since
    speak_text_now starts it new-session). Best-effort — a dead/finished child is a
    no-op, and any error is swallowed so the watcher never dies on a stray press.

    stop_player=False skips the ~1.7s `termux-media-player stop` am-boot: the caller is
    about to `play` a replacement IMMEDIATELY (cache HIT), and the single Android player is
    latest-wins, so the new play silences the old one — paying a separate stop just adds a
    ~1.7s am-boot of dead air per scrub press. Pass True only on a cache MISS, where the
    ~5s synth would otherwise let the old read keep talking before the new audio starts."""
    global _readback_proc
    proc = _readback_proc
    _readback_proc = None
    if proc is None or proc.poll() is not None:
        return  # nothing started yet, or it already finished on its own
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    if not stop_player:
        return  # the caller's imminent play replaces the old audio (latest-wins) — no am-boot stop
    # The wrapper we just killed had already handed the audio to the Android player
    # (detached); killpg of the wrapper group does NOT silence it, so stop the player too —
    # else the previous read keeps playing during the ~5s MISS synth before the new audio.
    try:
        subprocess.run(["termux-media-player", "stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass


def stop_now() -> None:
    """Silence TTS immediately: stop the shared Android player and kill the
    audio chain (piper_stream / paplay / termux-media-player). The warm
    piper_server daemon is intentionally left alive. Bound to VolumeDown."""
    try:
        subprocess.run(
            ["termux-media-player", "stop"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass
    _kill_audio_chain()
    _log("ACTION", "stop_now")


def speak_text_now(text: str, owner: str = "manual", priority: str = "active",
                   track: bool = False, save_wav: str = "") -> bool:
    """Synthesize + play arbitrary text immediately, bypassing the spoken-ledger
    so already-spoken content is re-read on demand. Mirrors _speak_inner's
    piper_stream hand-off (stdin + CZYTAJ_TID/CZYTAJ_PRIORITY). Returns True if
    playback was started."""
    speakable = strip_markdown(text or "")
    if not speakable or not any(ch.isalnum() for ch in speakable):
        _log("ACTION", "speak_text_now", "nothing-speakable")
        return False
    speakable = _truncate_to_sentence(speakable, SPEAK_MAX_CHARS)
    if not (os.path.isfile(PIPER_BIN) and os.path.isfile(PIPER_STREAM)):
        _log("ACTION", "speak_text_now", "missing-piper")
        return False
    preheat_audio()
    child_env = dict(os.environ)
    child_env["CZYTAJ_TID"] = owner or "manual"
    child_env["CZYTAJ_PRIORITY"] = priority
    if save_wav:                    # RC2: fill the read-back cache with THIS on-demand synth
        try:                        # so the next identical VolumeUp is an instant HIT. Keyed by
            os.makedirs(os.path.dirname(save_wav), exist_ok=True)  # the SAME raw turn text the
            child_env["CZYTAJ_SAVE_WAV"] = save_wav                # caller reads with → no prefix,
        except OSError:                                           # always faithful (RG1-immune).
            pass
    try:
        proc = subprocess.Popen(
            [sys.executable or "python3", PIPER_STREAM],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
    except (FileNotFoundError, OSError) as e:
        _log("ACTION", "speak_text_now", "spawn-fail", repr(e))
        return False
    if track:                       # read-back scrubbing: remember this child so the
        global _readback_proc       # NEXT VolumeUp can interrupt it (no concurrent reads)
        _readback_proc = proc
    try:
        proc.communicate(input=speakable.encode("utf-8"), timeout=2)
    except subprocess.TimeoutExpired:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
    except (BrokenPipeError, OSError):
        pass
    _log("ACTION", "speak_text_now", "len=", len(speakable))
    return True


def _transcript_for_project(proj_path: str) -> str:
    """Most-recent transcript jsonl for a project cwd (e.g. /root/projekty/KFG-Addons).
    Claude Code stores transcripts under ~/.claude/projects/<cwd with '/'→'-'>/."""
    import glob
    proj_path = (proj_path or "").strip()
    if not proj_path:
        return ""
    encoded = "-" + proj_path.strip("/").replace("/", "-")
    cands = glob.glob(os.path.expanduser(f"~/.claude/projects/{encoded}/*.jsonl"))
    if not cands:  # fallback: match the encoded dir ending in the project basename
        base = os.path.basename(proj_path.rstrip("/"))
        if base:
            cands = glob.glob(os.path.expanduser(f"~/.claude/projects/*{base}/*.jsonl"))
    if not cands:
        return ""
    try:
        return max(cands, key=os.path.getmtime)
    except OSError:
        return cands[0]


_tmux_active_cache = {"t": 0.0, "v": ""}
TMUX_ACTIVE_TTL_S = 2.5  # RC4: was 1.5 — the live tmux probe spawns a subprocess (~0.2-0.4s);
                         # the active window can't change between rapid scrub presses, so cache it
                         # a bit longer to also cover slightly slower repeat presses (still well
                         # under a real window switch the user would make between separate reads).


def _tmux_active_transcript() -> str:
    """Cached wrapper around the live tmux probe — caches the resolved transcript for
    TMUX_ACTIVE_TTL_S so rapid VolumeUp presses don't each pay a tmux subprocess spawn
    (the measured ~0.3-0.5s pre-synth gap). A real window switch is picked up within ~1.5s."""
    now = time.monotonic()
    if now - _tmux_active_cache["t"] < TMUX_ACTIVE_TTL_S:
        return _tmux_active_cache["v"]
    v = _tmux_active_transcript_raw()
    _tmux_active_cache["t"] = now
    _tmux_active_cache["v"] = v
    return v


def _tmux_active_transcript_raw() -> str:
    """Transcript of the tmux window currently on TOP, read LIVE from the tmux
    server at press time. czytaj runs under Termux's uid (via PRoot), so — unlike
    the Voice Keyboard, a separate app uid that must relay through a Termux
    RUN_COMMAND — it can open tmux's private socket directly and ask which window
    is active RIGHT NOW. That matches the user's fast window-hopping (send a
    message, immediately switch to the next window) with NO switch-time lag: the
    keyboard flag is written just before tmux finishes switching, so on rapid
    presses it records the window you came FROM (off-by-one); reading tmux live
    sidesteps that race entirely. Best-effort: no tmux / no socket / any error →
    '' so the caller falls back to the keyboard flag and markers."""
    import glob
    prefix = TERMUX_PREFIX
    home = TERMUX_HOME
    tmux_bin = os.path.join(prefix, "bin", "tmux")
    if not os.path.isfile(tmux_bin):
        return ""
    socks = glob.glob(os.path.join(prefix, "var", "run", "tmux-*", "default"))
    if not socks:
        return ""

    def _mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0
    # Newest socket first, but skip one with NO server behind it: a stale tmux-0 (plain `tmux` run
    # from PRoot) is newer than the real tmux-10387 and used to blank this probe (2026-10-10).
    out = ""
    for sock in sorted(socks, key=_mtime, reverse=True):
        try:
            r = subprocess.run(
                [tmux_bin, "-S", sock, "list-panes", "-a", "-F",
                 "#{session_attached} #{session_activity} #{pane_active}#{window_active} #{pane_current_path}"],
                capture_output=True, text=True, timeout=4,
            )
        except (subprocess.SubprocessError, OSError):
            continue
        if r.returncode == 0 and r.stdout.strip():
            out = r.stdout
            break
    # pane_active+window_active ("11") is PER SESSION — a detached background session (e.g.
    # auto-wznow) has its own "11" pane, which used to win as the first line (2026-10-10: Vol+ in
    # StairsForYou read another window). Only sessions shown on a client count; newest activity wins.
    path, best = "", -1
    for line in out.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 4 or parts[2] != "11" or not parts[0].isdigit() or int(parts[0]) < 1:
            continue
        act = int(parts[1]) if parts[1].isdigit() else 0
        if act > best:
            path, best = parts[3].strip(), act
    if not path:
        return ""
    if path == home or path.startswith(home + "/"):  # native Termux home → PRoot /root
        path = "/root" + path[len(home):]
    return _transcript_for_project(path)


def _resolve_active_transcript() -> str:
    """Transcript jsonl for VolumeUp/read-back. Priority:
    0) LIVE tmux active window — czytaj runs under Termux's uid (PRoot) so it can
       read tmux's socket directly and ask which window is on top RIGHT NOW; the
       most accurate signal and immune to the keyboard flag's switch-time lag.
    1) keyboard-written focused-window flag (ACTIVE_WINDOW_FLAG) — fallback for
       when tmux isn't in use / is unreachable.
    2) global active-session marker (last session that got a user prompt).
    3) most-recently-modified transcript anywhere.
    Each step falls through, so it degrades cleanly when an earlier signal is absent."""
    import glob
    # 0) live tmux active window — read at press time, immune to the keyboard
    #    flag's switch-time off-by-one race. Falls through if tmux isn't in use.
    t = _tmux_active_transcript()
    if t:
        return t
    # 1) keyboard-written focused window
    try:
        proj = open(ACTIVE_WINDOW_FLAG).read().strip()
    except OSError:
        proj = ""
    if proj:
        t = _transcript_for_project(proj)
        if t:
            return t
    # 2) active-session marker (basename), then 3) most-recent anywhere
    tid = ""
    try:
        with open(ACTIVE_SESSION_FILE) as f:
            tid = f.read().splitlines()[0].strip()
    except (OSError, IndexError):
        tid = ""
    candidates: list[str] = []
    if tid:
        candidates = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{tid}"))
    if not candidates:
        candidates = glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl"))
    if not candidates:
        return ""
    try:
        return max(candidates, key=lambda p: os.path.getmtime(p))
    except OSError:
        return candidates[0]


_turn_texts_cache: dict = {}   # path → (key, val); one entry per window (Kamil 2026-12-12: a car tap on a
                               # window re-parsed its whole transcript, ~1.4 s — the list had parsed it, but
                               # the one-entry cache held only the last window). The key (mtime, size) makes
                               # it exact: any write re-parses. Small: at most _TURN_TEXTS_MAX paths.
_TURN_TEXTS_MAX = 12


NOTE_KEEP_CHARS = 400   # a note before a tool call this long is still written to Kamil
FLAG = "Kamil:"         # a message that starts so is written to him, however short (2026-12-12)
_DO_KAMILA_RE = re.compile(r"(?:^|[;&|]\s*)python3?\s+\S*do_kamila\.py\s*<<-?\s*'?\"?(\w+)'?\"?\s*\n(.*?)\n\s*\1\s*$",
                           re.S | re.M)   # run with python, not a file written by `cat > do_kamila.py`


def _do_kamila_text(block) -> str:
    """The message of a Bash call to do_kamila.py (heredoc), or ''."""
    if not (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash"):
        return ""
    cmd = (block.get("input") or {}).get("command") or ""
    if "do_kamila.py" not in cmd:
        return ""
    m = _DO_KAMILA_RE.search(cmd)
    return m.group(2).strip() if m else ""


def is_reply(stop_reason, text: str) -> bool:
    """A message written TO Kamil, not a note on the way (Kamil 2026-12-12: the short notes and the
    thinking aloud between tool calls buried the answer to his message — previous/next had to hunt
    for it). A reply ends the turn (stop_reason end_turn / max_tokens / none recorded); a note is
    followed by a tool call (stop_reason tool_use) — unless it is long, or starts with [FLAG]."""
    return stop_reason != "tool_use" or len(text) >= NOTE_KEEP_CHARS or text.lstrip().startswith(FLAG)


def _turn_texts(transcript_path: str) -> list[str]:
    """Each assistant message written to Kamil ([is_reply]; plus the text asking him a question),
    oldest→newest — the granularity previous/next and VolumeUp step back through (n-th from the
    end), the window list's preview and the read-back cache. Notes between tool calls are left out
    (2026-12-12); the live auto-read still speaks them as they come.

    M5 (audit 2026-06-15): memoized by (path, mtime, size) for a short TTL so a rapid VolumeUp
    scrub burst — and precache.py's n=1..N loop (which calls this once per turn) — don't
    re-readlines()+json.loads the whole, ever-growing transcript on every call before the
    cached wav plays. Invalidates the instant the transcript grows (mtime or size changes)."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return []
    home_real = os.path.realpath(os.path.expanduser("~/.claude"))
    try:
        path_real = os.path.realpath(transcript_path)
    except OSError:
        return []
    if not path_real.startswith(home_real + os.sep):
        return []
    try:
        st = os.stat(transcript_path)
        key = (path_real, st.st_mtime, st.st_size)   # any transcript change → new key → re-parse
    except OSError:
        key = None
    hit = _turn_texts_cache.get(key[0]) if key is not None else None
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return []
    entries: list = []
    asks: set = set()      # message ids that ask Kamil something (AskUserQuestion)
    for line in lines:
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("type") != "assistant":
            continue
        m = msg.get("message", {})
        content = m.get("content", [])
        if not isinstance(content, list):
            continue
        if any(isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "AskUserQuestion"
               for c in content):
            asks.add(m.get("id"))
        parts = [c["text"] for c in content
                 if isinstance(c, dict) and c.get("type") == "text" and c.get("text")]
        joined = "\n".join(parts).strip()
        if joined:
            entries.append((m.get("id"), m.get("stop_reason"), joined))
        for c in content:   # a message sent through do_kamila.py: always to Kamil
            said = _do_kamila_text(c)
            if said:
                entries.append((m.get("id"), "do_kamila", said))
    msgs = [t for mid, stop, t in entries if stop == "do_kamila" or is_reply(stop, t) or mid in asks]
    if key is not None:
        if len(_turn_texts_cache) >= _TURN_TEXTS_MAX and key[0] not in _turn_texts_cache:
            _turn_texts_cache.pop(next(iter(_turn_texts_cache)))
        _turn_texts_cache[key[0]] = (key, msgs)
    return msgs


# ── Read-back audio cache (instant re-read of recent messages) ──────────────
# Synthesising a whole message is ~4.7s/438ch — most of read-back's perceived lag
# (the key itself arrives in ~3s). So we keep the last N assistant turns PER SESSION
# pre-synthesised on disk: a VolumeUp re-read of a recent message then plays a ready
# wav with ZERO synth. Hard-capped (max 5/session, oldest evicted; old session dirs
# pruned) so the phone never clutters. Files live in a Termux-shared dir that
# termux-media-player can open (PRoot paths are invisible to it).
READBACK_CACHE_MAX = 5             # wavs kept per session (oldest evicted)
READBACK_CACHE_MAX_SESSIONS = 8    # session dirs kept (older pruned)


def _safe_mtime(p: str) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


def _readback_cache_base() -> str:
    return first_writable_dir(READBACK_CACHE_DIRS)


def _readback_session_dir(session: str) -> str:
    base = _readback_cache_base()
    if not base:
        return ""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session or "pane")[:80]
    return os.path.join(base, safe)


def _readback_key(text: str, settings: dict) -> str:
    """Cache key = text + voice + tempo, so changing either in the Czytanie tab never replays
    a wav synthesised with the old voice/speed (stale entries just age out via eviction)."""
    synth = f"{settings['voice']}|{length_scale_for(settings['speed'])}"
    return hashlib.sha1(((text or "") + "\0" + synth).encode("utf-8", "replace")).hexdigest()


def _readback_cache_path(session: str, text: str) -> str:
    d = _readback_session_dir(session)
    if not d:
        return ""
    # settings read per call: the long-lived watcher must see a voice change made after it started
    return os.path.join(d, _readback_key(text, load_settings()) + ".wav")


def _readback_cache_get(session: str, text: str) -> str:
    """Path to the cached wav for (session, turn-text), or '' if absent. Touches it so
    eviction is LRU (the just-played one survives)."""
    p = _readback_cache_path(session, text)
    try:
        if p and os.path.getsize(p) > 44:   # > an empty wav header
            os.utime(p, None)
            return p
    except OSError:
        pass
    return ""


def _readback_cache_evict(session: str) -> None:
    """Keep only the newest READBACK_CACHE_MAX wavs in a session dir, and reap any leaked
    intermediates (.tmp / .raw / .srv.raw) a SIGKILL'd precache left behind."""
    d = _readback_session_dir(session)
    try:
        entries = os.listdir(d)
    except OSError:
        return
    now = time.time()
    for f in entries:
        if f.endswith(".tmp") or f.endswith(".raw") or ".tmp.part" in f:   # ".raw" also matches ".srv.raw"
            fp = os.path.join(d, f)
            try:
                if now - _safe_mtime(fp) > 120:
                    os.unlink(fp)
            except OSError:
                pass
    # ".tmp." = a precache's pieces still being synthesized (<name>.wav.<pid>.tmp.partN.wav) — not a
    # cached message; deleting them made its join fail (JOIN-FAIL, 2026-11-25). A killed precache's
    # leftovers are reaped above once 120 s stale.
    wavs = [os.path.join(d, f) for f in entries if f.endswith(".wav") and ".tmp." not in f]
    wavs.sort(key=_safe_mtime, reverse=True)
    for old in wavs[READBACK_CACHE_MAX:]:
        try:
            os.unlink(old)
        except OSError:
            pass


def _readback_cache_prune_sessions() -> None:
    """Keep only the newest READBACK_CACHE_MAX_SESSIONS session dirs — no clutter."""
    base = _readback_cache_base()
    if not base:
        return
    try:
        dirs = [os.path.join(base, x) for x in os.listdir(base)]
        dirs = [x for x in dirs if os.path.isdir(x)]
    except OSError:
        return
    if len(dirs) <= READBACK_CACHE_MAX_SESSIONS:
        return
    dirs.sort(key=_safe_mtime, reverse=True)
    import shutil
    for old in dirs[READBACK_CACHE_MAX_SESSIONS:]:
        shutil.rmtree(old, ignore_errors=True)


def precache_turn(transcript_path: str, n: int = 1) -> None:
    """Pre-synthesise the n-th-from-last assistant turn into the read-back cache so the
    next VolumeUp on it is instant. Run in the BACKGROUND (Stop hook when reading is on,
    or after a read-back miss). No-op if already cached or nothing speakable."""
    turns = _turn_texts(transcript_path)
    if not turns:
        return
    n = max(1, min(int(n), len(turns)))
    text = turns[-n]
    session = os.path.basename(transcript_path)
    if _readback_cache_get(session, text):
        return  # already cached
    dst = _readback_cache_path(session, text)
    if not dst:
        return
    speakable = _truncate_to_sentence(strip_markdown(text or ""), SPEAK_MAX_CHARS)
    if not speakable or not any(ch.isalnum() for ch in speakable):
        return
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import piper_stream
        from pathlib import Path
        piper_stream.set_window_voice(window_voice(transcript_path))   # the window's own voice
    except Exception as e:
        _log("PRECACHE", "setup-fail", repr(e))
        return
    tmp = dst + ".%d.tmp" % os.getpid()   # per-process tmp: two concurrent precache.py
    try:                                  # for the same turn must not clobber one shared tmp
        ok = piper_stream.synthesize_warm(speakable, Path(tmp), bg=True)   # yields to live reads
    except Exception as e:
        _log("PRECACHE", "synth-fail", repr(e))
        ok = False
    if ok and os.path.exists(tmp):
        try:
            os.replace(tmp, dst)
            _readback_cache_evict(session)
            _readback_cache_prune_sessions()
            _log("PRECACHE", "ok", session[:20], "n=", n, "len=", len(speakable))
        except OSError:
            pass
    else:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _play_cached(wav_path: str, owner: str) -> bool:
    """Play a cached read-back wav via piper_stream's PLAY_WAV mode (instant — no synth)
    with the same pause / Voice-Typer / channel handling. Tracked so a rapid next
    VolumeUp can interrupt it (mirrors speak_text_now)."""
    global _readback_proc
    if not os.path.isfile(PIPER_STREAM):
        return False
    preheat_audio()
    child_env = dict(os.environ)
    child_env["CZYTAJ_TID"] = owner or "manual"
    child_env["CZYTAJ_PRIORITY"] = "active"
    child_env["CZYTAJ_PLAY_WAV"] = wav_path
    try:
        proc = subprocess.Popen(
            [sys.executable or "python3", PIPER_STREAM],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, env=child_env,
        )
    except (FileNotFoundError, OSError) as e:
        _log("ACTION", "play_cached", "spawn-fail", repr(e))
        return False
    _readback_proc = proc
    return True


def is_readback_playing() -> bool:
    """True iff our last read-back is still audibly playing — a VolumeUp now means
    'go one further back' (scrub). Cheap: polls our tracked child, no media query."""
    p = _readback_proc
    return p is not None and p.poll() is None


def _spawn_precache(transcript_path: str, n: int = 1) -> None:
    """Fire-and-forget background pre-synth of a turn into the cache."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "precache.py")
    if not (transcript_path and os.path.isfile(script)):
        return
    try:
        subprocess.Popen(
            [sys.executable or "python3", script, transcript_path, str(n)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except (FileNotFoundError, OSError):
        pass


def read_message_back(n: int = 1) -> bool:
    """Read the n-th assistant turn counting back from the most recent (1 = last
    message, 2 = the one before, …). Clamped to the oldest available. Bound to VolumeUp.
    CACHE HIT → play a pre-synthesised wav instantly; MISS → synth on demand and
    background-cache it for next time."""
    path = _resolve_active_transcript()
    if not path:
        _log("ACTION", "read_back", "no-active-transcript")
        return False
    turns = _turn_texts(path)
    if not turns:
        _log("ACTION", "read_back", "no-turns")
        return False
    n = max(1, min(int(n), len(turns)))
    text = turns[-n]
    session = os.path.basename(path)
    # Check the cache BEFORE interrupting the prior read, so we know whether the next play
    # is immediate (HIT) or ~5s away (MISS) — that decides whether the prior-read stop needs
    # the ~1.7s `termux-media-player stop` am-boot at all.
    cached = _readback_cache_get(session, text)
    snippet = repr(text[:40])  # which message actually played, to compare vs press count
    if cached:
        # HIT: kill the old wrapper but DON'T pay the stop am-boot — _play_cached's play
        # replaces the old audio (latest-wins) in ~0.3s. Saves ~1.7s per scrub press.
        _stop_previous_readback(stop_player=False)
        _log("ACTION", "read_back", "n=", n, "of", len(turns), "CACHE-HIT", "first40=", snippet)
        return _play_cached(cached, owner=session)
    # MISS: synth is ~5s away — stop the old audio NOW so it isn't still talking during synth.
    _stop_previous_readback(stop_player=True)
    _log("ACTION", "read_back", "n=", n, "of", len(turns), "len=", len(text), "miss", "first40=", snippet)
    ok = speak_text_now(text, owner=session, priority="active", track=True,
                        save_wav=_readback_cache_path(session, text))  # RC2: miss synth fills the cache
    _spawn_precache(path, n)   # also warm look-back turns in the background (no-ops n if already saved)
    return ok


def readback_cached_wav(n: int = 1) -> str:
    """Cached wav of the n-th assistant turn back in the active session, or '' (no session /
    not cached yet). For the in-app playback bridge: the Voice Keyboard plays it itself."""
    path = _resolve_active_transcript()
    turns = _turn_texts(path) if path else []
    if not turns:
        return ""
    n = max(1, min(int(n), len(turns)))
    return _readback_cache_get(os.path.basename(path), turns[-n])


def readback_target(n: int = 1) -> "tuple[str, str, str]":
    """(speakable text, read-back cache path, cached wav or '') of the n-th message back in the
    active session — the keyboard-played read (2026-12-06). ('', '', '') when there is none."""
    path = _resolve_active_transcript()
    turns = _turn_texts(path) if path else []
    if not turns:
        return "", "", ""
    raw = turns[-max(1, min(int(n), len(turns)))]
    session = os.path.basename(path)
    speakable = _truncate_to_sentence(strip_markdown(raw), SPEAK_MAX_CHARS)
    if not any(ch.isalnum() for ch in speakable):
        return "", "", ""
    return speakable, _readback_cache_path(session, raw), _readback_cache_get(session, raw)



PREVIEW_CHARS = 220   # the keyboard's card shows about two sentences, never a wall of text


def preview_head(raw: str, limit: int = PREVIEW_CHARS) -> str:
    """The first two sentences of a message, as the keyboard's card shows it (Kamil 2026-12-07)."""
    text = strip_markdown(raw).lstrip(" .")
    head = " ".join(re.split(r"(?<=[.!?\u2026])\s+", text)[:2])
    if len(head) > limit:
        head = head[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "\u2026"
    return head


def readback_preview(n: int = 1) -> dict:
    """The card above the screen while a read is on its way (Kamil 2026-12-07): the head of the n-th
    message back, of the one before it (older) and after it (newer); "" where there is none.
    writing = Claude is still writing the next one (the card offers it right of the newest).
    n = 0 / count = 0 when the active session has no messages. No side effects."""
    path = _resolve_active_transcript()
    turns = _turn_texts(path) if path else []
    writing = bool(path) and claude_writing(path)
    if not turns:
        return {"n": 0, "count": 0, "text": "", "older": "", "newer": "", "writing": writing}
    n = max(1, min(int(n), len(turns)))
    head = lambda k: preview_head(turns[-k]) if 1 <= k <= len(turns) else ""
    return {"n": n, "count": len(turns), "text": head(n), "older": head(n + 1), "newer": head(n - 1),
            "writing": writing}

WRITING_STALE_S = 600.0   # a transcript untouched this long is not "being written" (crash, Esc)


def not_a_prompt(m: dict) -> bool:
    """A user entry nobody typed: a hook's note (isMeta) or a compaction's summary (Kamil 2026-12-15:
    Claude Code now compacts an idle session on its own, "Compacted while idle"; the summary is
    written as a user message, so a window long done showed "Claude pisze" and "odpowiedziałeś")."""
    return bool(m.get("isMeta") or m.get("isCompactSummary") or m.get("isVisibleInTranscriptOnly"))


def claude_writing(path: str = "", now: "float | None" = None) -> bool:
    """True iff Claude is still working in this window: the newest prompt / tool step has no
    final answer yet (Kamil 2026-12-06 — Vol+ while the reply was still streaming read the
    previous one: a message reaches the transcript only once it is complete). Judged from the
    transcript tail: a user prompt or tool result, or an assistant entry that did not end the
    turn, is last. An interrupt or an old transcript is not writing."""
    path = path or _resolve_active_transcript()
    try:
        if (now or time.time()) - os.path.getmtime(path) > WRITING_STALE_S:
            return False
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 262144))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return False
    for line in reversed(tail):
        try:
            m = json.loads(line)
        except ValueError:
            continue
        kind = m.get("type")
        if kind == "assistant":
            return m.get("message", {}).get("stop_reason") not in ("end_turn", "max_tokens", "stop_sequence")
        if kind == "user":
            if not_a_prompt(m):
                continue
            c = m.get("message", {}).get("content")
            texts = [c] if isinstance(c, str) else [x.get("text", "") for x in (c or [])
                                                     if isinstance(x, dict) and x.get("type") == "text"]
            return not any(t.lstrip().startswith("[Request interrupted") for t in texts)
    return False


def claude_asking(path: str = "") -> "dict | None":
    """Claude waits for Kamil's answer to a question (AskUserQuestion) in this window: its newest
    assistant entry asks and no tool result came after it (Kamil 2026-12-15: the car and the phone
    panel showed "pracuje" while Claude sat waiting for him — the turn never ended, so it looked like
    writing). → {"question": the first question's text, "ts": its timestamp}; None = not asking.
    No staleness: a question stays open until he answers, however long."""
    path = path or _resolve_active_transcript()
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 262144))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return None
    for line in reversed(tail):
        try:
            m = json.loads(line)
        except ValueError:
            continue
        kind = m.get("type")
        if kind == "user":
            if not_a_prompt(m):
                continue
            return None   # his prompt or a tool result came after: nothing open
        if kind != "assistant":
            continue      # system / attachment / snapshot entries don't close a question
        c = (m.get("message") or {}).get("content")
        for x in c if isinstance(c, list) else []:
            if isinstance(x, dict) and x.get("type") == "tool_use" and x.get("name") == "AskUserQuestion":
                qs = (x.get("input") or {}).get("questions") or []
                q = qs[0].get("question", "") if qs and isinstance(qs[0], dict) else ""
                return {"question": str(q), "ts": m.get("timestamp") or ""}
        return None
    return None


def turn_has_text(path: str = "") -> bool:
    """Claude already wrote a message in the current turn (since the last prompt) — one sent before
    a tool call while the turn goes on (Kamil 2026-12-08: Vol+ waited for the turn to end instead of
    reading the message already on screen). Tool results and meta entries don't end the search.
    Reads ever larger tails: a turn's tool output can be megabytes (live: the text sat 1.4 MB back)."""
    path = path or _resolve_active_transcript()
    try:
        size = os.path.getsize(path)
    except (OSError, TypeError):
        return False
    span = 262144
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(max(0, size - span))
                tail = f.read(size - max(0, size - span)).decode("utf-8", "replace").splitlines()
        except OSError:
            return False
        for line in reversed(tail):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            kind = m.get("type")
            c = m.get("message", {}).get("content")
            if kind == "assistant":
                if any(isinstance(x, dict) and x.get("type") == "text" and x.get("text", "").strip()
                       for x in (c if isinstance(c, list) else [])):
                    return True
            elif kind == "user" and not not_a_prompt(m):
                if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
                    continue
                return False   # the prompt that started this turn
        if span >= size:
            return False
        span *= 4


def active_project_dir() -> str:
    """Project dir of the session on top (the read-back target): the transcript's last "cwd"."""
    path = _resolve_active_transcript()
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return ""
    for line in reversed(tail):
        try:
            cwd = json.loads(line).get("cwd")
        except ValueError:
            continue
        if cwd:
            return cwd
    return ""


def read_last_message() -> bool:
    """Re-read the latest assistant turn (n=1). Kept for compatibility."""
    return read_message_back(1)
