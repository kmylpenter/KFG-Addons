#!/usr/bin/env python3
"""czytaj volume-key watcher.

Reads raw kernel key events from the volume-key input device via Shizuku and
maps the hardware volume keys to czytaj actions while reading mode is ON:

    Volume Down  -> pause / resume the current TTS (media-player style, toggles)
    Volume Up    -> re-read the active session's last message from the top

Why a raw binary read (dd) instead of `getevent`: piping `getevent -l` through
the Shizuku shell block-buffered its stdout — events arrived in bursts or not at
all, and a connection that went stale after device sleep delivered nothing while
the process stayed alive. `dd bs=24` does a raw write() per event (no stdio
buffering) so each press reaches us immediately, and a select() idle-timeout
restarts a silent reader so a stale Shizuku/sleep connection self-heals.

getevent is PASSIVE: the keys still change system volume (consuming them would
need EVIOCGRAB, which blocks volume control entirely). We only ACT on the press,
and only while reading is ON, so volume control isn't hijacked when idle.

Lifecycle: spawned by toggle.sh on the first project ON; killed on the last OFF.
"""
from __future__ import annotations

import fcntl
import hashlib
import glob
import json
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _speak import (  # noqa: E402
    _log, read_message_back, readback_cached_wav, is_readback_playing, _run_shell, _stop_previous_readback,
    active_project_dir, readback_target, claude_writing, readback_preview, turn_has_text,
)
from czytaj_paths import (  # noqa: E402  — SSOT for paths (audit 2026-06-15)
    FLAG_DIR, SHIZUKU_FLAG, KEYPAUSE_STATE, PLAYING_MARKER, PREHEAT_MARKER, AUDIO_START_STAMP, AUDIO_GAP_STAMP,
    TERMUX_FLAGS_DIR, WATCHER_LOCK as LOCK_FILE, load_settings, save_settings, PIPER_VOICES, available_voices,
    RUN_DIR, length_scale_for, window_voices, change_window_voice, is_wilga, WILGA_VOICE_NAMES,
)
ADB = os.environ.get("CZYTAJ_ADB", "/data/data/com.termux/files/usr/bin/adb")

# Keep the shared Piper synth daemon WARM for the always-on read-back remote (audit 2026-06-15).
# Without this, an on-demand VolumeUp read-back with auto-read OFF falls to a ~18-48s COLD synth —
# the daemon only auto-spawns while a reading flag exists. A sentinel flag (NOT a project sha1, so
# _speak.is_active() stays False → NO auto-read) keeps piper_server._flags_present() true so the
# daemon stays warm; `piper_server.py start` spawns it (in a fresh process — never os.fork() this
# multi-threaded watcher) so the FIRST read-back is already warm. Idle daemon = ~0% CPU / ~111MB
# RAM (audit: battery-free). Re-checked periodically so a died daemon self-heals.
_KEEPWARM_SENTINEL = os.path.join(FLAG_DIR, ".keepwarm-readback")
_KEEPWARM_INTERVAL_S = 60.0
_last_keepwarm = 0.0

# M1 (audit 2026-06-15): the watcher stays PARENT of the periodic Popen children it spawns
# (keepwarm's `piper_server start`, keepalive's silence `play`) — start_new_session does NOT
# reparent them and nothing wait()s, so they accrue as <defunct> zombies (~72/hr in-car from
# the keepalive alone). Track each handle and poll() it from the idle loop to reap. (The dd
# reader in _stream is already reaped via proc.wait in its finally; the short-lived _speak
# hook Popens are reaped by their own process exit.)
_pending_children: "list[subprocess.Popen]" = []


def _track_child(proc: "subprocess.Popen") -> None:
    _pending_children.append(proc)


def _reap_children() -> None:
    for p in _pending_children[:]:
        if p.poll() is not None:   # poll() reaps an exited child (non-blocking waitpid)
            _pending_children.remove(p)


def _keep_daemon_warm(force: bool = False) -> None:
    global _last_keepwarm
    now = time.monotonic()
    if not force and now - _last_keepwarm < _KEEPWARM_INTERVAL_S:
        return
    _last_keepwarm = now
    try:
        open(_KEEPWARM_SENTINEL, "a").close()
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            [sys.executable or "python3",
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "piper_server.py"), "start"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _track_child(proc)   # M1: reap in the idle loop (this 'start' child exits fast)
    except (OSError, ValueError) as e:
        _log("VOLKEY", "keepwarm-fail", repr(e))

# INSTANT path: the Voice Typer accessibility service writes this flag the moment a
# volume key is pressed (see thoughts/shared/petla/czytaj-volume-keys-CONTRACT.md),
# bypassing the ~3s Shizuku/adb key-DELIVERY floor that the evdev reader below is
# stuck with. One line "up <ms>" / "down <ms>"; the ms timestamp is unique per press
# so the poller tells a NEW press from a stale flag. VERIFIED on-device: accessibility
# onKeyEvent fires even with the SCREEN OFF, so this path covers all cases.
KEYTRIGGER_FLAG = os.environ.get(
    "CZYTAJ_KEYTRIGGER_FLAG",
    os.path.join(TERMUX_FLAGS_DIR, "czytaj-keytrigger.flag"),
)
KEYTRIGGER_POLL_S = 0.08      # how often to poll the trigger flag (~instant, negligible cost)
FLAG_ECHO_WINDOW_S = 20.0     # (evdev fallback only) suppression window for the echo of an
                             # accessibility press — unreliable here, hence evdev is off by default.
# The evdev/Shizuku reader was the original key path, but delivery is slow (~3-11s) and
# flaky, and its DELAYED echo of an accessibility press double-fired the action (read the
# last message, then a beat later scrubbed to the 2nd-last). Suppressing that echo proved
# unreliable in this runtime (FUSE file mtimes stale; in-memory flags not seen across the
# poller/evdev threads). Since accessibility covers screen-on AND screen-off, the evdev
# reader is OFF by default; set CZYTAJ_EVDEV_FALLBACK=1 to re-enable it (e.g. if the
# accessibility service can't be granted) — accepting that its echo may double-fire.
EVDEV_FALLBACK = os.environ.get("CZYTAJ_EVDEV_FALLBACK", "0") == "1"

# struct input_event on 64-bit Linux (aarch64): struct timeval {long sec; long usec;}
# = 16 bytes, then __u16 type + __u16 code + __s32 value = 8 bytes -> 24 total.
_EV_SIZE = 24
_EV_FMT = "<qqHHi"
EV_KEY = 0x01
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
PRESS = 1  # value: 1=down/press, 0=up/release, 2=autorepeat (we act on press only)

DEBOUNCE_S = 0.4               # ignore a repeat of the same key within this window
RESPAWN_DELAY_S = 3.0          # back-off after the reader exits
IDLE_RECHECK_S = 5.0           # poll interval while Shizuku/rish is unavailable
READER_IDLE_RESTART_S = 60.0  # heal a STALE reader fast. The Shizuku dd stream goes SILENT
                              # (process alive, delivering nothing) after device doze, so the
                              # select() idle-timeout re-spawns it within ~a minute of silence.
                              # Restarts are cheap because the device path is cached (no re-probe).
DEVICE_ENV = "CZYTAJ_VOLUME_DEVICE"
# Foreground gate: the volume keys drive czytaj ONLY while the user is actually
# looking at Termux (the terminal is the focused app). Pressed from any other app /
# home screen / lock screen they just do their normal volume job — so a stray press
# (e.g. at bedtime) can't trigger a re-read, while on-demand read-last stays
# available any time you're in the terminal. Termux also intercepts the keys when
# it is foreground, so this is exactly when they DON'T change the system volume.
TERMUX_PKG = "com.termux"
FG_CACHE_TTL_S = 30.0  # foreground changes slowly; cache long so back-to-back presses (which
                       # land 10-40s apart through the slow relay) don't each re-pay the ~1.8s
                       # dumpsys focus check. 30s still re-blocks the bedtime stray-press case.
FG_FALSE_TTL_S = 4.0   # but cache a NEGATIVE (not-foreground) only briefly: on the lock-screen
                       # gate a stale False is the HARMFUL direction — it would suppress a legit
                       # in-Termux read-back for up to 30s right after unlocking — so self-heal fast.
FG_PROBE_DEAD_S = 300.0  # privileged probe FAILED (Shizuku gone → rish "Request timeout" after ~7s,
                         # 2026-10-05): don't re-pay that per press; re-try it after 5 min.

# Local pause state for a FAST VolumeDown toggle — avoids a slow `termux-media-player
# info` round-trip on every press. Self-correcting: after one press it matches reality.
_paused = False
# FS3: filesystem mirror of _paused. The UPS hook removes this on every new prompt, so the
# watcher's in-memory _paused (which goes stale when a new turn stops+restarts the player)
# is re-synced across processes — the first VolumeDown after a new turn then PAUSES the
# fresh audio instead of sending a resume to nothing. KEYPAUSE_STATE comes from czytaj_paths.
# Lock-screen gate: piper_stream heartbeats this marker while czytaj audio is actually
# playing (see piper_stream.py PLAYING_MARKER). A volume key on a LOCKED screen drives czytaj
# only while this is fresh (so pause/scrub work on what's playing) — otherwise the press was
# meant only to change the volume and we must NOT fire a spurious read-back. PLAYING_MARKER
# now comes from czytaj_paths (was a "MUST match piper_stream.py" copy — now genuinely SSOT).
PLAYING_MARKER_FRESH_S = 12.0  # > the longest play-loop cycle (the 10s `info` timeout + 0.3s sleep;
                               # `info` takes 4-7 s, 2026-11-26) so playing audio never reads stale

# Read-back counter: VolumeUp reads the last message; pressed again while a read is
# still playing it steps one message further back (2=previous, 3=older, …). Resets to
# the last message once playback has finished (idle) before the next press.
_readback_n = 0
_last_read_ts = 0.0
READBACK_WINDOW_S = 5.0   # rapid-tap window for scrubbing further back. Short now that the
                          # accessibility path delivers presses INSTANTLY (the old 45s was for
                          # the slow ~10-40s relay and made SEPARATE presses chain into a scrub,
                          # so a single press read the 3rd-from-last). Scrub ALSO triggers while a
                          # read is still playing (is_readback_playing). Reset to 1 on VolumeDown.


def _shizuku_ready() -> bool:
    return os.path.isfile(SHIZUKU_FLAG)


_fg_cache = {"t": 0.0, "v": False, "dead_t": None}


def _fg_probe_dead() -> bool:
    """True while the last foreground probe could not run at all (no Shizuku/ADB, or it timed out)."""
    t = _fg_cache["dead_t"]
    return t is not None and time.monotonic() - t < FG_PROBE_DEAD_S


def _termux_foreground() -> bool:
    """True iff Termux is the focused/foreground app (checked via the focused
    window's package). Cached for FG_CACHE_TTL_S so a burst of presses stays snappy.
    Fails CLOSED (False) on error: if we can't confirm the user is in Termux, leave
    the keys to their normal volume job rather than risk a spurious re-read."""
    now = time.monotonic()
    # Asymmetric TTL: cache a True (Termux really foreground) long so snappy read-back bursts
    # don't re-pay the ~1.8s dumpsys, but cache a False only briefly so a stale "not foreground"
    # (which would wrongly suppress an in-Termux read-back right after unlocking) self-heals fast.
    ttl = FG_CACHE_TTL_S if _fg_cache["v"] else FG_FALSE_TTL_S
    if now - _fg_cache["t"] < ttl:
        return _fg_cache["v"]
    if _fg_probe_dead():
        return False
    # M14 (audit 2026-06-15): route the privileged probe through _speak._run_shell (Shizuku-
    # preferred, ADB fallback, one privileged-shell path for the whole addon) instead of a bare
    # rish call. timeout_s=8: rish runs ~4s under PRoot's Android-14 writable-dex check, so a 4s
    # timeout fired ~2/3 of the time → false "not foreground" → read-back wrongly skipped. _run_shell
    # returns "" on ANY failure, so TERMUX_PKG-not-in-"" fails CLOSED exactly as the old try did.
    ok, out = _run_shell("dumpsys window 2>/dev/null | grep -m1 mCurrentFocus", timeout_s=8.0)
    _fg_cache["dead_t"] = None if ok else now
    val = TERMUX_PKG in out
    _fg_cache["t"] = now
    _fg_cache["v"] = val
    return val


# M4 (audit 2026-06-15): refresh the foreground cache from the idle loop (OFF the press path)
# so the first VolumeUp after a >30s gap doesn't pay the ~4-8s rish dumpsys probe INLINE before
# audio. Throttled below FG_CACHE_TTL_S so the True cache stays continuously warm while reading.
_last_fg_prewarm = 0.0
FG_PREWARM_S = 25.0


def _prewarm_fg() -> None:
    global _last_fg_prewarm
    # Only KEEP an already-hot foreground cache warm; do NOT burn an idle ~8s rish probe just to
    # re-confirm "not foreground" (when Termux isn't focused presses are volume-only anyway, and
    # the next real in-Termux press refreshes the cache). Avoids a wasted probe every FG_PREWARM_S
    # while a reading-on session sits in another app / on the lock screen.
    if not _fg_cache["v"]:
        return
    now = time.monotonic()
    if now - _last_fg_prewarm < FG_PREWARM_S:
        return
    _last_fg_prewarm = now
    try:
        _termux_foreground()   # refresh the cache off the press path; the return value is ignored
    except Exception:
        pass


def _single_instance() -> "int | None":
    """Hold an exclusive lock so only one watcher runs. Returns the held fd (keep
    it open for the process lifetime) or None if another instance owns it."""
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    return fd


def _discover_volume_device() -> str:
    """/dev/input/eventN exposing the volume keys (gpio_keys), or '' (caller then
    reads event0). Parsed on the Android side via awk so only the single path
    crosses the rish relay. Retried — getevent -lp occasionally returns empty."""
    override = os.environ.get(DEVICE_ENV, "").strip()
    if override:
        return override
    script = ("getevent -lp 2>/dev/null | "
              "awk '/^add device/{d=$4} /KEY_VOLUMEUP/{print d; exit}'")
    for _ in range(3):
        try:
            out = subprocess.run(["rish", "-c", script],
                                 capture_output=True, text=True, timeout=15).stdout.strip()
        except (subprocess.SubprocessError, FileNotFoundError, OSError):
            out = ""
        if out:
            return out.splitlines()[0].strip()
        time.sleep(0.5)
    return ""


def _media(cmd: str) -> None:
    try:
        subprocess.run(["termux-media-player", cmd],   # each call takes 3-7 s from PRoot (2026-12-06): a
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)   # 4 s cut killed a `stop`
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass


# Keep the CPU awake while reading mode is ON. The Shizuku key-reader FREEZES when
# the device dozes (a slept CPU delivers no dd events) — that was every "I pressed
# and nothing happened" after a quiet spell or a pause. A partial wakelock, held by
# main() for as long as ANY project has reading on, stops the doze so every press
# reaches us; released when all reading is off (battery back to normal, on-demand
# keys still work best-effort). Tracked so we never spawn a redundant lock/unlock.
_wake_held = False


def _wake_lock() -> None:
    global _wake_held
    if _wake_held:
        return
    try:
        subprocess.run(["termux-wake-lock"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
        _wake_held = True
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass


def _wake_unlock() -> None:
    global _wake_held
    if not _wake_held:
        return
    _wake_held = False
    try:
        subprocess.run(["termux-wake-unlock"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass


def _toggle_pause() -> None:
    """VolumeDown: pause the current TTS at its position, or resume if paused —
    media-player style. Uses a local state flag (no slow status query) for snappy
    response, sending termux-media-player pause/play accordingly."""
    global _paused, _readback_n
    # M2: mutate the shared state atomically; run the slow _media() subprocess OUTSIDE the lock.
    with _action_lock:
        _readback_n = 0  # VolumeDown breaks any VolumeUp read-back scrubbing sequence
        # FS3: if we believe we're paused but the cross-process marker is gone, a new turn
        # restarted the player since our pause → treat as NOT paused so this press PAUSES the
        # fresh audio. (Contract: VolumeDown pauses the CURRENT clip only; it does NOT mute
        # future turns — use /pauza for a timed mute. FS6: intentional, documented here.)
        if _paused and not os.path.exists(KEYPAUSE_STATE):
            _paused = False
        if _paused:
            _paused = False
            try:
                os.unlink(KEYPAUSE_STATE)
            except OSError:
                pass
            action = "play"
        else:
            _paused = True
            try:
                open(KEYPAUSE_STATE, "w").close()
            except OSError:
                pass
            action = "pause"
    _media(action)
    _log("VOLKEY", "resume" if action == "play" else "pause")


def _next_readback_n(playing: bool) -> "tuple[int, bool]":
    """Advance the VolumeUp scrub state: one further back while a read-back is playing or the
    press follows the last within READBACK_WINDOW_S, else back to the last message (n=1)."""
    global _paused, _readback_n, _last_read_ts
    now = time.monotonic()
    # M2: compute scrub + mutate the shared state atomically.
    with _action_lock:
        _paused = False
        try:
            os.unlink(KEYPAUSE_STATE)   # FS3: reading clears the pause-state marker (no longer paused)
        except OSError:
            pass
        scrub = playing or (now - _last_read_ts) < float(load_settings()["scrub_s"])
        _readback_n = _readback_n + 1 if scrub else 1
        _last_read_ts = now
        return _readback_n, scrub


def _prev_readback_n() -> int:
    """Double VolumeDown (key=fwd from the keyboard, Kamil 2026-10-24): one message FORWARD —
    undo a scrub that went one too far — never past the newest (n=1). Keeps the scrub window
    open so a following Vol+ continues from here."""
    global _paused, _readback_n, _last_read_ts
    with _action_lock:
        _paused = False
        try:
            os.unlink(KEYPAUSE_STATE)
        except OSError:
            pass
        _readback_n = max(1, _readback_n - 1)
        _last_read_ts = time.monotonic()
        return _readback_n


def _read_back() -> None:
    """VolumeUp: read the LAST message. Step one further back (scrub) only when the user
    is clearly continuing — either a read-back is still PLAYING (pressed while listening)
    OR this press follows the last within READBACK_WINDOW_S (rapid taps). Otherwise reset
    to the last message. is_readback_playing() polls our own child (no slow media query)."""
    n, scrub = _next_readback_n(is_readback_playing())
    _log("VOLKEY", "VolumeUp -> read-back", n, "scrub" if scrub else "fresh")
    try:
        read_message_back(n)   # slow (synth/playback) — runs with the captured n, outside the lock
    except Exception as e:  # never let one bad action kill the watcher
        _log("VOLKEY", "read-back-error", repr(e))


# Shared dispatch for BOTH input paths (evdev reader + accessibility trigger flag).
# A module-level debounce makes the SAME physical press act once even if both paths
# deliver it. The evdev path also stands down while the accessibility flag was written
# recently (`_flag_recent`) — its echo of that same press arrives seconds late and would
# double-fire. NB: that liveness check reads the flag FILE's mtime, NOT an in-memory flag.
# A bool set by the poller thread was observed NOT to be visible to the evdev thread in
# this runtime (while `_paused` was), so the filesystem is the reliable shared channel.
_dispatch_lock = threading.Lock()
_last_fire: "dict[int, float]" = {}
# M2/M3 (audit 2026-06-15): serialize the compound read-modify-write on the read-back state
# globals (_readback_n / _paused / _last_read_ts). VolumeDown and VolumeUp debounce PER-CODE,
# so a near-simultaneous down+up each spawn their OWN _gated_action thread and would race the
# RMW (the GIL does NOT make `x = x + 1` atomic). _bt_keepalive (main thread) also snapshots
# _last_read_ts under this lock. Held ONLY around the in-memory state mutation — never across
# the slow read_message_back()/_media() I/O — so pause/scrub stay responsive.
_action_lock = threading.Lock()


def _flag_recent() -> bool:
    """True iff the accessibility trigger flag (or its .tmp) was written within
    FLAG_ECHO_WINDOW_S — i.e. the accessibility path is live and a concurrent evdev event
    is just its slow echo. Filesystem-based (file mtime) so it is reliable across the
    poller thread and the evdev thread."""
    now = time.time()
    for p in (KEYTRIGGER_FLAG, KEYTRIGGER_FLAG + ".tmp"):
        try:
            if now - os.path.getmtime(p) < FLAG_ECHO_WINDOW_S:
                return True
        except OSError:
            pass
    return False


def _czytaj_audio_playing() -> bool:
    """True iff czytaj is actively playing audio right now — piper_stream heartbeats
    PLAYING_MARKER during playback (covers auto-read AND read-back), or our own tracked
    read-back child is still alive. Fast + cross-process; no slow media query."""
    try:
        if time.time() - os.path.getmtime(PLAYING_MARKER) < PLAYING_MARKER_FRESH_S:
            return True
    except OSError:
        pass
    try:
        return is_readback_playing()
    except Exception:
        return False


def _reading_on() -> bool:
    """True iff /czytaj is ON in at least one project (a real <key>.flag; the watcher's own
    .keepwarm-readback dotfile in FLAG_DIR doesn't count — glob skips dotfiles)."""
    return bool(glob.glob(os.path.join(FLAG_DIR, "*.flag")))


def _gated_action(code: int) -> None:
    """Lock-screen GATE + the action. The accessibility service passes the volume key THROUGH
    (volume always changes) and writes the trigger flag even on the keyguard, because it can't
    tell Termux (FLAG_SECURE → package reads as null) from the lock screen. So gate HERE: drive
    czytaj only if (a) czytaj is currently playing — so pause/scrub work on a LOCKED screen — or
    (b) Termux is genuinely the foreground app (dumpsys mCurrentFocus DOES distinguish it from
    the keyguard). Otherwise the press was meant only to change the volume; don't fire a spurious
    read-back of the last message. Runs in the dispatch thread so a cold _termux_foreground
    (~1.8s) never blocks key detection.
    No probe available (Shizuku withdrawn, 2026-10-05) → trust the accessibility flag: the
    service itself only writes it while Termux is foreground AND the keyguard is unlocked."""
    # No /czytaj gate (Kamil 2026-10-10): /czytaj switches AUTO-reading only; an on-demand read-back
    # from a volume key in Termux works with reading OFF everywhere too.
    st = load_settings()
    if not st["keys"]:
        _log("VOLKEY", "skip", "keys OFF in settings")
        return
    if st["swap"]:
        code = KEY_VOLUMEUP if code == KEY_VOLUMEDOWN else KEY_VOLUMEDOWN
    if not (_czytaj_audio_playing() or _termux_foreground() or _fg_probe_dead()):
        _log("VOLKEY", "skip", "locked/other-app + no audio (volume-only)")
        return
    if code == KEY_VOLUMEDOWN:
        _toggle_pause()
    else:
        _read_back()


def _stop_termux_audio() -> None:
    """Silence czytaj's Termux-side audio (auto-read or an old read-back) before the keyboard
    plays a read-back itself. termux-media-player stop costs ~2.4s from PRoot → detached thread.
    Ask "is Termux playing?" BEFORE killing our read-back child: the kill clears it, and with the
    heartbeat older than its window the answer was "no" → Termux kept reading under the keyboard's
    read-back (live 2026-12-06, two reads at once). Its player is not latest-wins with ours."""
    playing = _czytaj_audio_playing()
    _stop_previous_readback(stop_player=False)
    if playing:
        threading.Thread(target=_media, args=("stop",), daemon=True).start()


def _at_readback_n(n: int) -> int:
    """key=at from the keyboard's card (Kamil 2026-12-07): he swiped to the n-th message back and it
    is read now. The scrub state follows it, so a Vol+ while it plays goes back from here."""
    global _paused, _readback_n, _last_read_ts
    with _action_lock:
        _paused = False
        try:
            os.unlink(KEYPAUSE_STATE)
        except OSError:
            pass
        _readback_n = max(1, int(n))
        _last_read_ts = time.monotonic()
        return _readback_n


def _preview(n: int) -> dict:
    """readback_preview that never fails a press: {} when the transcript can't be read."""
    try:
        return readback_preview(n)
    except Exception as e:
        _log("VOLKEY", "preview-error", repr(e))
        return {}


def _newest_readback_n() -> int:
    """Vol+ on a paused read-back (Kamil 2026-11-25): start again from the newest message. A Vol+
    pressed before the new reply reached the transcript read the previous one, and every further
    Vol+ only went further back (a paused player counts as playing → scrub). The scrub window
    stays open, so the next Vol+ while this plays goes back from here."""
    global _readback_n
    with _action_lock:
        _readback_n = 0
    return _next_readback_n(True)[0]


def _press(key: str, fg: str, app_playing: bool, paused: bool = False, stream: bool = False,
           at: int = 1) -> "tuple[int, bytes]":
    """In-app playback bridge (2026-10-06): the Voice Keyboard got a volume key and asks what to
    do. fg = termux | locked | other (as the keyboard sees it); app_playing = its own player is
    on; key = up | down | fwd (double VolumeDown: one message forward). Returns (200, wav) →
    keyboard plays it; 202 → cache miss, Termux synthesises+plays it;
    204 → nothing for the keyboard to play (volume-only, or handled here, e.g. a pause).
    key = at reads the `at`-th message back (the keyboard's card, swiped there)."""
    if not load_settings()["keys"]:   # no /czytaj gate: on-demand works with reading OFF (2026-10-10)
        return 204, b""
    if stream:
        return _press_stream(key, fg, app_playing, paused, at)
    if fg != "termux" and not (app_playing or _czytaj_audio_playing()):
        return 204, b""   # locked / other app and nothing reading → the press was only for volume
    if key == "down":
        if _czytaj_audio_playing():
            _toggle_pause()   # Termux-side audio; the keyboard pauses its OWN player locally
        return 204, b""
    if key == "fwd":
        n, scrub = _prev_readback_n(), True
    elif key == "at":
        n, scrub = _at_readback_n(at), True
    elif paused:   # the keyboard's own read-back is paused by the user → from the newest again
        n, scrub = _newest_readback_n(), False
    else:
        n, scrub = _next_readback_n(app_playing or is_readback_playing())   # either player still reading
    wav = readback_cached_wav(n)
    if not wav:
        _log("VOLKEY", "bridge read-back", n, "MISS → termux synth")
        _miss["t"], _miss["pending"] = time.time(), True
        threading.Thread(target=_read_back_miss, args=(n,), daemon=True).start()
        return 202, b""
    _stop_termux_audio()
    with open(wav, "rb") as f:
        data = f.read()
    _log("VOLKEY", "bridge read-back", n, "scrub" if scrub else "fresh", "HIT bytes=", len(data))
    return 200, data


# ── Keyboard-played reads (2026-12-06) ────────────────────────────────────────────────────────
# Kamil: "no sound, then two reads at once". Each termux-media-player call takes 3-7 s from PRoot
# (play 7.4 s measured), `stop` had a 4 s cut and never landed, so a MISS read in Termux played on
# under the keyboard's next read-back. A keyboard that sends stream=1 now plays EVERY key-press read
# itself: a MISS is synthesized chunk by chunk (piper_stream --synth-chunks) into a stream dir and
# the keyboard fetches /chunk?id=&i= (blocks until that chunk exists; 204 past the last, 410 once a
# newer press or a Vol− replaced the stream). One player, no Termux:API on the key path.
# Also: Vol+ while Claude is still writing in that window waits for the new message (a message
# reaches the transcript only when complete, so Vol+ read the previous one); a second Vol+ while
# waiting reads what is there now.
KB_STREAM_ROOT = os.path.join(RUN_DIR, "kbstream")
KB_WAIT_MAX_S = 300.0
KB_CHUNK_WAIT_S = 90.0
_kbs = {"id": 0, "dir": "", "proc": None, "waiting": False, "busy": False}
_kbs_lock = threading.Lock()


def _kb_cancel() -> bool:
    """Drop the current keyboard stream (a newer press, or Vol− while it is still on its way).
    True if one was still on its way (waiting or synthesizing)."""
    with _kbs_lock:
        was = _kbs["waiting"] or _kbs["busy"]
        _kbs["id"] += 1
        _kbs["waiting"] = _kbs["busy"] = False
        proc, _kbs["proc"] = _kbs["proc"], None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    return was


def _kb_stream_start(n: int, wait_new: bool, target=None) -> int:
    _kb_cancel()
    with _kbs_lock:
        sid = _kbs["id"]
        d = os.path.join(KB_STREAM_ROOT, str(sid))
        _kbs.update(dir=d, waiting=wait_new, busy=True)
    try:   # older stream dirs: only the current one is ever served
        import shutil
        for old in os.listdir(KB_STREAM_ROOT):
            if old != str(sid):
                shutil.rmtree(os.path.join(KB_STREAM_ROOT, old), ignore_errors=True)
    except OSError:
        pass
    os.makedirs(d, exist_ok=True)
    threading.Thread(target=_kb_stream_run, args=(sid, d, n, wait_new, target), daemon=True).start()
    return sid


def _kb_current(sid: int) -> bool:
    return _kbs["id"] == sid


def _kb_stream_run(sid: int, d: str, n: int, wait_new: bool, target=None) -> None:
    try:
        if wait_new:
            from _speak import _resolve_active_transcript, _turn_texts
            path = _resolve_active_transcript()
            base = len(_turn_texts(path)) if path else 0
            t0 = time.monotonic()
            while _kb_current(sid) and time.monotonic() - t0 < KB_WAIT_MAX_S:
                if len(_turn_texts(path)) > base or not claude_writing(path):
                    break
                time.sleep(0.5)
            if not _kb_current(sid):
                return
            with _kbs_lock:
                _kbs["waiting"] = False
            _log("VOLKEY", "bridge stream", sid, f"new message after {time.monotonic() - t0:.1f}s")
        text, save, cached = (target or readback_target)(n)
        if not text:
            open(os.path.join(d, "failed"), "w").close()
            return
        if cached:   # the precache got there meanwhile
            import shutil
            shutil.copyfile(cached, os.path.join(d, ".part-000.tmp.wav"))
            os.replace(os.path.join(d, ".part-000.tmp.wav"), os.path.join(d, "part-000.wav"))
            with open(os.path.join(d, "total"), "w") as f:
                f.write("1")
            _log("VOLKEY", "bridge stream", sid, "n=", n, "HIT")
            return
        _log("VOLKEY", "bridge stream", sid, "n=", n, "synth len=", len(text), "first40=", repr(text[:40]))
        env = dict(os.environ)
        if save:
            os.makedirs(os.path.dirname(save), exist_ok=True)
            env["CZYTAJ_SAVE_WAV"] = save
            # the window's own voice (2026-12-20): its cache dir is named after its transcript
            from czytaj_paths import window_voice
            env["CZYTAJ_VOICE"] = window_voice(os.path.basename(os.path.dirname(save)))
        proc = subprocess.Popen([sys.executable or "python3", os.path.join(_HOOK_DIR, "piper_stream.py"),
                                 "--synth-chunks", d], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        with _kbs_lock:
            if not _kb_current(sid):
                proc.terminate()
                return
            _kbs["proc"] = proc
        proc.communicate(input=text.encode("utf-8"))
        if proc.returncode != 0 and not os.path.exists(os.path.join(d, "failed")):
            open(os.path.join(d, "failed"), "w").close()
    except Exception as e:
        _log("VOLKEY", "bridge stream", sid, "error", repr(e))
        try:
            open(os.path.join(d, "failed"), "w").close()
        except OSError:
            pass
    finally:
        with _kbs_lock:
            if _kbs["id"] == sid:
                _kbs["busy"] = _kbs["waiting"] = False


def _chunk(q: dict) -> "tuple[int, bytes]":
    """GET /chunk?id=&i= → 200 wav | 204 past the last chunk | 410 stream replaced | 500 synth
    failed | 504 not ready in time. Blocks until chunk i exists (the keyboard prefetches i+1 while
    i plays)."""
    try:
        sid, i = int(q.get("id", "")), int(q.get("i", ""))
    except ValueError:
        return 404, b""
    deadline = time.monotonic() + KB_CHUNK_WAIT_S
    while time.monotonic() < deadline:
        if not _kb_current(sid):
            return 410, b""
        d = _kbs["dir"]
        part = os.path.join(d, f"part-{i:03d}.wav")
        if os.path.isfile(part):
            with open(part, "rb") as f:
                return 200, f.read()
        try:
            with open(os.path.join(d, "total")) as f:
                if i >= int(f.read().strip() or "0"):
                    return 204, b""
        except (OSError, ValueError):
            pass
        if os.path.exists(os.path.join(d, "failed")):
            return 500, b""
        time.sleep(0.1)
    return 504, b""


def _reply_pending() -> bool:
    """Vol+ waits for the message being written only while this turn has none yet; one Claude sent
    before going on with tools is read at once (Kamil 2026-12-08). The card's at=0 ("Claude
    pisze…" slot) still waits for the next one."""
    return claude_writing() and not turn_has_text()


def _press_stream(key: str, fg: str, app_playing: bool, paused: bool, at: int = 1,
                  target=None) -> "tuple[int, bytes]":
    """/press from a keyboard that plays every read itself (stream=1). Termux never plays.
    A 202 carries `preview` (readback_preview): the keyboard's card shows what is on its way; a 200
    (cached wav) returns it as a third item, sent as the X-Czytaj-Preview header."""
    on_way = _kbs["waiting"] or _kbs["busy"]
    if fg != "termux" and not (app_playing or on_way):
        return 204, b""   # locked / other app and nothing reading → the press was only for volume
    if key == "down":
        if _kb_cancel():
            _log("VOLKEY", "bridge stream cancelled (Vol−)")
        return 204, b""
    if _czytaj_audio_playing():   # an auto-read playing in Termux: the keyboard's read replaces it
        _stop_termux_audio()
    writing_now = False
    if key == "fwd":
        n = _prev_readback_n()
    elif key == "at":   # at=0: the card's "Claude is writing" slot → the message on its way
        n = _at_readback_n(at)
        writing_now = at == 0 and claude_writing()
    elif paused:   # from the newest again — and that may still be being written (Kamil 2026-12-07)
        n = _newest_readback_n()
        writing_now = _reply_pending()
    elif _kbs["waiting"]:   # 2nd Vol+ while waiting for the message being written: read what is there
        _next_readback_n(False)
        n = 1
    else:
        n, scrub = _next_readback_n(app_playing or on_way)
        writing_now = not scrub and _reply_pending()
    if writing_now:
        sid = _kb_stream_start(1, wait_new=True)
        _log("VOLKEY", "bridge read-back: Claude still writing → stream", sid, "waits for the new message")
        return 202, json.dumps({"stream": sid, "waiting": True, "preview": _preview(1)}).encode()
    _kb_cancel()
    wav = target(n)[2] if target else readback_cached_wav(n)   # target: several messages at once (okna)
    if wav:
        with open(wav, "rb") as f:
            data = f.read()
        _log("VOLKEY", "bridge read-back", n, "HIT bytes=", len(data), "(stream keyboard)")
        return 200, data, _preview(n)   # the card stays ≥5 s even when the sound starts at once
    sid = _kb_stream_start(n, wait_new=False, target=target) if target else _kb_stream_start(n, wait_new=False)
    _log("VOLKEY", "bridge read-back", n, "MISS → stream", sid)
    return 202, json.dumps({"stream": sid, "preview": _preview(n)}).encode()


# ── Source "Sztab" (Kamil 2026-12-09) ─────────────────────────────────────────────────────────
# In the car he listens to the Terminator's Sztab (morning report, night cards, the loops' questions
# with A/B/C) — see sztab.py. The keyboard asks with src=sztab; n counts FROM THE FIRST item (not back
# from the newest), Vol+ / the car's "next" goes to the next one, "previous" (key=fwd) back. Same
# stream machinery, same read-back cache (session dir "sztab", keyed by the spoken text).
# Source "Trener" (Kamil 2026-12-12): the MaratonKiller coach's answers, newest first — trener.py, the
# same shape and the same handlers (src=trener).
LIST_SOURCES = ("sztab", "trener", "messenger")   # messenger: Kamil 2026-12-12, messenger.py
_lists = {src: {"n": 0, "items": [], "state": ""} for src in LIST_SOURCES}
_sztab = _lists["sztab"]


def _src_mod(src: str):
    import importlib
    return importlib.import_module(src if src in LIST_SOURCES else "sztab")


def _sztab_items(refresh: bool = False, src: str = "sztab") -> "list[dict]":
    m = _src_mod(src)
    data, state = m.load(refresh=refresh)
    lst = m.items(data)
    _lists[src].update(items=lst, state=state)
    return lst


def _sztab_target(n: int, lst: "list[dict] | None" = None, src: str = "sztab") -> "tuple[str, str, str]":
    """The stream gets the list it was pressed on: a refresh meanwhile does not shift the item."""
    from _speak import _readback_cache_path, _readback_cache_get
    lst = _lists[src]["items"] if lst is None else lst
    if not lst:
        return "", "", ""
    text = lst[max(1, min(int(n), len(lst))) - 1]["speak"]
    return text, _readback_cache_path(src, text), _readback_cache_get(src, text)


def _sztab_preview(n: int, refresh: bool = False, src: str = "sztab") -> dict:
    m = _src_mod(src)
    try:
        lst = _sztab_items(refresh, src)
    except Exception as e:
        _log("SZTAB", src, "preview-error", repr(e))
        lst = []
    return m.preview(lst, n or max(1, _lists[src]["n"]), _lists[src]["state"])


def _press_sztab(key: str, at: int = 1, src: str = "sztab") -> "tuple[int, bytes]":
    """/press?src=sztab|trener: key = at (item `at`, 1 = first) | up (next) | fwd (previous) | down (stop).
    200 cached wav (+ preview), 202 {stream, preview}, 204 nothing (empty list / Vol−)."""
    if key == "down":
        if _kb_cancel():
            _log("SZTAB", "stream cancelled (Vol−)")
        return 204, b""
    st = _lists[src]
    lst = _sztab_items(src=src)
    if not lst:
        _log("SZTAB", src, "press", key, "empty list, state=", st["state"])
        return 204, b""
    if _czytaj_audio_playing():
        _stop_termux_audio()
    cur = st["n"]
    n = at if key == "at" else (cur - 1 if key == "fwd" else cur + 1)
    n = st["n"] = max(1, min(int(n), len(lst)))
    _kb_cancel()
    pv = _src_mod(src).preview(lst, n, st["state"])
    text, _save, wav = _sztab_target(n, lst, src)
    if wav:
        with open(wav, "rb") as f:
            data = f.read()
        _log("SZTAB", src, "press", key, "n=", n, "HIT bytes=", len(data))
        return 200, data, pv
    sid = _kb_stream_start(n, wait_new=False, target=lambda k: _sztab_target(k, lst, src))
    _log("SZTAB", src, "press", key, "n=", n, "MISS → stream", sid, "len=", len(text))
    return 202, json.dumps({"stream": sid, "preview": pv}).encode()


# ── Source "Okna" (Kamil 2026-12-11) ───────────────────────────────────────────────────────────
# Android Auto lists the open Claude Code windows; picking one switches Termux to it (tmux, works with
# the screen off) and reads its newest reply — then everything acts on that window. See okna.py.

def _okna_list() -> dict:
    import okna
    wins, busy = okna.windows_busy()
    out = okna.listing(wins, okna.window_info(wins, busy))
    _log("OKNA", "list", out["count"], "windows")
    return out


def _press_okno(win_id: str) -> "tuple[int, bytes]":
    """/press?src=okna&w=@3: show that window, then read its newest reply (like the card's key=at n=1)."""
    import okna
    import _speak
    # Faster (Kamil 2026-12-12, "szukam wiadomości" 5 s in the car): the window's transcript comes from
    # the listed windows (no tmux probe) and the switch runs beside the read, not before it (~1 s each).
    w = next((x for x in okna.windows_recent() if x["id"] == win_id), None)
    t = _speak._transcript_for_project(w["path"]) if w else ""
    if not t:   # unknown window: the old, sure way
        if not okna.select(win_id):
            _log("OKNA", "select failed", win_id)
            return 204, b""
        _speak._tmux_active_cache["t"] = 0.0   # the read must resolve the window just put on top
        _log("OKNA", "selected", win_id)
        return _press_stream("at", "termux", False, False, at=1)

    def _switch():
        ok = okna.select(win_id)
        _log("OKNA", "selected" if ok else "select FAILED", win_id, "(beside the read)")
    threading.Thread(target=_switch, daemon=True).start()
    _speak._tmux_active_cache.update(t=time.monotonic(), v=t)   # the read resolves this window now
    # every message since his last prompt not heard from a pick yet, oldest first (Kamil 2026-12-18)
    turns = _speak._turn_texts(t)
    k = okna.unheard(t, turns)
    okna.mark_heard(t, len(turns))
    if k > 1:
        _log("OKNA", "read", k, "messages not heard yet in", win_id)
        return _press_stream("at", "termux", False, False, at=1, target=okna.several_target(t, k))
    return _press_stream("at", "termux", False, False, at=1)


def _okno_step(q: dict) -> dict:
    """/okno?w=@3: that window on screen, no read. /okno?step=1 (or -1): put the next Claude Code window on screen, no read (the car's "Okno"
    button); play then reads that window's newest reply. /okno alone: just which window is on
    screen. → {"ok", "id", "window"}."""
    import okna
    import _speak
    if q.get("w"):   # /okno?w=@3: that window on screen, no read (the Claude car app's first tap)
        wid = q["w"]
        wins = okna.windows_recent()   # only for its name: no second tmux call (~1 s)
        ok = okna.select(wid)
        _speak._tmux_active_cache["t"] = 0.0
        name = next((w["name"] for w in wins if w["id"] == wid), "")
        _log("OKNA", "select", "ok" if ok else "FAILED", wid, name)
        return {"ok": ok, "id": wid, "window": name}
    wins = okna.windows()
    if q.get("step") not in ("1", "-1"):
        w = next((x for x in wins if x["active"]), None)
        return {"ok": bool(w), "id": w["id"] if w else "", "window": w["name"] if w else ""}
    wid = okna.next_id(wins, -1 if q.get("step") == "-1" else 1)
    ok = bool(wid) and okna.select(wid)
    _speak._tmux_active_cache["t"] = 0.0
    name = next((w["name"] for w in wins if w["id"] == wid), "")
    _log("OKNA", "step", "ok" if ok else "FAILED", wid, name)
    return {"ok": ok, "id": wid, "window": name}


def _send(q: dict) -> dict:
    """/send?enter=1&text=…: type into / press Enter in the window on top (the car's "Wyślij",
    dictation done in the car with the screen off)."""
    import okna
    text = q.get("text", "")
    ok, name = okna.send(text, enter=q.get("enter") == "1", win_id=q.get("w", ""))
    _log("OKNA", "send", "ok" if ok else "FAILED", name, "chars=", len(text), "enter=", q.get("enter") == "1")
    return {"ok": ok, "window": name}


# The keyboard shows a glowing dot from a Vol+ press until the sound starts (Kamil 2026-11-24: with a
# synth taking seconds he couldn't tell whether the press worked, so he pressed again). After a 202
# it polls /started: started = an AUDIO-START since that press; alive = the read is still on its way
# (the read-back thread, or its piper_stream) — not alive and not started = it failed, drop the dot.
_miss = {"t": 0.0, "pending": False}


def _read_back_miss(n: int) -> None:
    try:
        read_message_back(n)
    finally:
        _miss["pending"] = False


def _started() -> dict:
    """gap = this read is between two chunks (one ended, the next not sounding yet): the keyboard
    shows its dot again for that silence (Kamil 2026-11-25). paused = Vol− paused it."""
    try:
        start_t = os.path.getmtime(AUDIO_START_STAMP)
    except OSError:
        start_t = 0.0
    try:
        gap_t = os.path.getmtime(AUDIO_GAP_STAMP)
    except OSError:
        gap_t = 0.0
    # file mtimes come from the kernel's coarse clock (a tick behind time.time()) → small slack
    started = start_t >= _miss["t"] - 0.2
    return {"started": started, "alive": _miss["pending"] or is_readback_playing(),
            "gap": started and gap_t > start_t,
            "paused": _paused}   # keyboard's car wake lets the car have its radio back while paused (2026-12-06)


BRIDGE_PORT = int(os.environ.get("CZYTAJ_BRIDGE_PORT", "47321"))
_HOOK_DIR = os.path.dirname(os.path.abspath(__file__))


def _voices() -> "list[str]":
    return available_voices()   # piper .onnx files + Wilga's voices when installed (2026-12-05)


def _status() -> dict:
    """What the keyboard's Czytanie tab shows: settings + reading state of the project on top."""
    proj = active_project_dir()
    flag = os.path.join(FLAG_DIR, hashlib.sha1(os.path.realpath(proj).encode()).hexdigest() + ".flag") if proj else ""
    st = load_settings()
    return {**st, "voices": _voices(), "project": os.path.basename(proj),
            "reading": bool(flag) and os.path.isfile(flag), "anyReading": _reading_on(),
            # a voice per window (2026-12-20): only while a Wilga voice is chosen
            "windowVoices": window_voices() if is_wilga(st["voice"]) else {},
            "wilgaVoices": list(WILGA_VOICE_NAMES)}


def _toggle_active_project() -> dict:
    proj = active_project_dir()
    if proj:
        subprocess.run(["bash", os.path.join(_HOOK_DIR, "toggle.sh")], env={**os.environ, "CLAUDE_PROJECT_DIR": proj},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        _log("VOLKEY", "bridge toggle", proj)
    return _status()


def _restart_synth_daemon() -> None:
    """The warm daemon loaded the old voice/tempo at start → stop it and start a fresh one."""
    import piper_server
    try:
        with open(piper_server.PID_FILE) as f:
            os.kill(int(f.read().strip()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    subprocess.run(["pkill", "-f", "piper-daemon -m|wilga_daemon\\.py --voice"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    _keep_daemon_warm(force=True)
    _log("VOLKEY", "bridge synth daemon restarted for", load_settings()["voice"])


# Voice samples for the keyboard's Czytanie tab (2026-12-05): ▶ next to each voice plays this,
# synthesized with that voice at the current speed. Numbers and a time on purpose — that is where
# the engines differ (piper's eSpeak vs Wilga's own Polish front end).
SAMPLE_TEXT = ("Dzień dobry. Spotkanie przeniesiono na 14:30, zostało jeszcze około 45 minut. "
               "Jedziemy do Krakowa z 5 kotami i 2 psami.")
SAMPLE_DIR = os.path.join(RUN_DIR, "samples")
_sample_lock = threading.Lock()   # one synth at a time; a second tap on the same voice gets the cached one


def _sample(q: dict) -> "tuple[int, bytes]":
    """GET /sample?voice=… → (200, wav bytes) | 404 unknown voice | 500 synth failed. One-shot in a
    child with the voice in its env — the warm daemon keeps the chosen voice. Cached per voice+speed."""
    voice = q.get("voice", "")
    if voice not in _voices():
        return 404, b""
    speed = float(load_settings()["speed"])
    key = hashlib.sha1(f"{voice}|{speed:.4f}|{SAMPLE_TEXT}".encode()).hexdigest()[:12]
    wav = os.path.join(SAMPLE_DIR, f"{voice}-{key}.wav")
    with _sample_lock:
        if not os.path.isfile(wav):
            os.makedirs(SAMPLE_DIR, exist_ok=True)
            tmp = wav[:-4] + ".tmp.wav"
            env = {**os.environ, "PIPER_VOICE": voice, "PIPER_LENGTH_SCALE": length_scale_for(speed)}
            env.pop("PIPER_SAMPLE_RATE", None)   # the child picks the rate of the voice's engine
            t0 = time.monotonic()
            try:
                p = subprocess.run([sys.executable or "python3", os.path.join(_HOOK_DIR, "piper_stream.py"),
                                    "--synth-to", tmp], input=SAMPLE_TEXT.encode(), env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
                ok = p.returncode == 0 and os.path.isfile(tmp)
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if not ok:
                _log("VOLKEY", "bridge sample FAIL", voice)
                return 500, b""
            os.replace(tmp, wav)
            _log("VOLKEY", "bridge sample synth", voice, f"{time.monotonic() - t0:.1f}s")
    with open(wav, "rb") as f:
        return 200, f.read()


def _set(q: dict) -> dict:
    before = load_settings()
    changes = {}
    for k in ("voice", "speed", "scrub_s"):
        if k in q:
            changes[k] = q[k]
    for k in ("keys", "swap"):
        if k in q:
            changes[k] = q[k] == "1"
    if "voice" in changes and changes["voice"] not in _voices():
        changes.pop("voice")
    if q.get("window") and q.get("wvoice"):   # the keyboard's "Zmień" next to a window
        ok = change_window_voice(q["window"], q["wvoice"])
        _log("VOLKEY", "bridge window voice", q["window"], q["wvoice"], "ok" if ok else "refused")
    after = save_settings(changes)
    if (after["voice"], after["speed"]) != (before["voice"], before["speed"]):
        threading.Thread(target=_restart_synth_daemon, daemon=True).start()
    return _status()


def _serve_bridge() -> None:
    """127.0.0.1-only HTTP endpoint for the keyboard: GET /press?key=up|down&fg=…&playing=0|1."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            ctype = "audio/wav"
            extra = {}
            try:
                if u.path == "/press" and q.get("src") in LIST_SOURCES:
                    res = _press_sztab(q.get("key", ""), int(q["n"]) if q.get("n", "").isdigit() else 1, q["src"])
                    st, body = res[0], res[1]
                    if len(res) > 2 and res[2]:
                        extra["X-Czytaj-Preview"] = json.dumps(res[2])
                    if st == 202 and body:
                        ctype = "application/json"
                elif u.path == "/preview" and q.get("src") in LIST_SOURCES:
                    n = int(q["n"]) if q.get("n", "").isdigit() else 0
                    st, body, ctype = 200, json.dumps(_sztab_preview(n, q.get("refresh") == "1", q["src"])).encode(), \
                        "application/json"
                elif u.path == "/list" and q.get("src") in LIST_SOURCES:
                    lst = _sztab_items(q.get("refresh") == "1", q["src"])
                    st, body, ctype = 200, json.dumps(_src_mod(q["src"]).listing(lst, _lists[q["src"]]["state"])).encode(), \
                        "application/json"
                elif u.path == "/list" and q.get("src") == "okna":
                    st, body, ctype = 200, json.dumps(_okna_list()).encode(), "application/json"
                elif u.path == "/press" and q.get("src") == "okna":
                    res = _press_okno(q.get("w", ""))
                    st, body = res[0], res[1]
                    if len(res) > 2 and res[2]:
                        extra["X-Czytaj-Preview"] = json.dumps(res[2])
                    if st == 202 and body:
                        ctype = "application/json"
                elif u.path == "/text":   # the lock-screen panel's reader: a whole message, no side effects
                    import okna
                    n = int(q["n"]) if q.get("n", "").isdigit() else 1
                    st, body, ctype = 200, json.dumps(okna.message_of(q.get("w", ""), n)).encode(), "application/json"
                elif u.path == "/messenger/status":
                    import messenger
                    st, body, ctype = 200, json.dumps(messenger.status()).encode(), "application/json"
                elif u.path == "/limit":   # the weekly limit for the lock-screen panel / car (limit.py)
                    import limit
                    st, body, ctype = 200, json.dumps(limit.read()).encode(), "application/json"
                elif u.path == "/okno":
                    st, body, ctype = 200, json.dumps(_okno_step(q)).encode(), "application/json"
                elif u.path == "/send" and q.get("src") == "trener":   # Nagraj with Trener picked (2026-12-16)
                    import trener
                    res = trener.ask(q.get("text", ""))
                    _log("TRENER", "ask", res.get("how"), "ok" if res.get("ok") else "FAILED", "chars=", len(q.get("text", "")))
                    st, body, ctype = 200, json.dumps(res).encode(), "application/json"
                elif u.path == "/send":
                    st, body, ctype = 200, json.dumps(_send(q)).encode(), "application/json"
                elif u.path == "/press":
                    res = _press(q.get("key", ""), q.get("fg", "other"), q.get("playing") == "1",
                                 paused=q.get("paused") == "1", stream=q.get("stream") == "1",
                                 at=int(q["n"]) if q.get("n", "").isdigit() else 1)
                    st, body = res[0], res[1]
                    if len(res) > 2 and res[2]:   # json.dumps escapes to ASCII: safe in a header
                        extra["X-Czytaj-Preview"] = json.dumps(res[2])
                    if st == 202 and body:
                        ctype = "application/json"
                elif u.path == "/chunk":
                    st, body = _chunk(q)
                elif u.path == "/sample":
                    st, body = _sample(q)
                elif u.path in ("/status", "/toggle", "/set", "/started", "/preview"):
                    fn = {"/status": lambda: _status(), "/toggle": _toggle_active_project, "/set": lambda: _set(q),
                          "/started": _started,
                          "/preview": lambda: _preview(int(q["n"]) if q.get("n", "").isdigit() else 1)}
                    st, body, ctype = 200, json.dumps(fn[u.path]()).encode(), "application/json"
                else:
                    st, body = 404, b""
            except Exception as e:  # never let one bad request kill the bridge
                _log("VOLKEY", "bridge-error", repr(e))
                st, body = 500, b""
            self.send_response(st)
            self.send_header("Content-Type", ctype if body else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self):
            """POST /messenger: the keyboard's snapshot of Messenger conversations (messenger.py)."""
            st = 404
            try:
                if urlparse(self.path).path == "/messenger":
                    import messenger
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= messenger.MAX_BODY:
                        kept = messenger.save(self.rfile.read(n))
                        _log("MESSENGER", "snapshot", kept, "conversations")
                        st = 204
                    else:
                        st = 413
            except Exception as e:
                _log("MESSENGER", "post-error", repr(e)[:200])
                st = 400
            self.send_response(st)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):   # keep czytaj.log clean
            pass

    try:
        ThreadingHTTPServer(("127.0.0.1", BRIDGE_PORT), H).serve_forever()
    except OSError as e:
        _log("VOLKEY", "bridge-bind-fail", repr(e))


def _dispatch_key(code: int, *, trusted_fg: bool) -> None:
    """Act on one volume-key press. `trusted_fg=True` (accessibility flag path) skips
    the ~1.8s foreground check — the service already gated on Termux-foreground before
    writing the flag, and that skip is what keeps the flag path INSTANT. The evdev path
    (`trusted_fg=False`) is a FALLBACK for when the accessibility service isn't granted:
    while the flag was written recently (`_flag_recent`) the evdev reader stands down so
    its slow echo can't double-fire the action."""
    if code not in (KEY_VOLUMEDOWN, KEY_VOLUMEUP):
        return
    if not trusted_fg:
        if _flag_recent():
            _log("VOLKEY", "evdev-standdown (accessibility live)")
            return  # accessibility handled this press; we're just its slow echo
        if not _termux_foreground():
            return  # Termux not focused → leave the keys to their normal volume job
        _log("VOLKEY", "evdev-act (fallback; no recent accessibility flag)")
    with _dispatch_lock:
        now = time.monotonic()
        if now - _last_fire.get(code, 0.0) < DEBOUNCE_S:
            return
        _last_fire[code] = now
    # FS1: run the (slow) action in a DETACHED thread so the poller/evdev reader returns
    # IMMEDIATELY to detect the NEXT press. The lock-screen GATE runs inside the thread too
    # (_gated_action), so a cold _termux_foreground (~1.8s) can't block key detection either.
    # The debounce above already deduped THIS press; _stop_previous_readback() inside
    # read_message_back interrupts the prior child so a fresh tap scrubs rather than overlaps.
    threading.Thread(target=_gated_action, args=(code,), daemon=True).start()


def _parse_keytrigger(path: str) -> "tuple[str, str] | None":
    """Parse one trigger file into (key, ts), or None when absent/empty/garbage.
    `key` is 'up'/'down'; `ts` is the app's per-press millis token used to dedup."""
    try:
        with open(path) as f:
            line = f.readline().strip()
    except OSError:
        return None
    if not line:
        return None
    parts = line.split()
    key = parts[0].lower()
    if key not in ("up", "down"):
        return None
    ts = parts[1] if len(parts) > 1 else line  # tolerate a no-timestamp flag (can't dedup)
    return key, ts


def _read_keytrigger() -> "tuple[str, str] | None":
    """Most-recent press as (key, ts). The app writes czytaj-keytrigger.flag atomically
    (temp + rename), but Android's File.renameTo can FAIL on emulated/FUSE shared
    storage — leaving the valid content orphaned in the .tmp (observed on-device). So
    read BOTH the final flag and its .tmp and return whichever carries the newer ts;
    ts-dedup in the poller makes reading the same press from either file idempotent."""
    cands = []
    for p in (KEYTRIGGER_FLAG, KEYTRIGGER_FLAG + ".tmp"):
        r = _parse_keytrigger(p)
        if r:
            cands.append(r)
    if not cands:
        return None

    def _newest(rt: "tuple[str, str]"):
        try:
            return (1, int(rt[1]))   # numeric millis → compare as numbers
        except (ValueError, TypeError):
            return (0, rt[1])        # non-numeric token → lexical fallback
    return max(cands, key=_newest)


def _poll_keytrigger() -> None:
    """Daemon loop: watch the accessibility-written trigger flag and dispatch the
    instant the app reports a press. Diffs the per-press timestamp so each physical
    press fires once; seeds from the current flag at startup so a stale flag left by a
    previous session doesn't fire on launch. This is the path that removes the ~3s
    key-delivery floor while the screen is ON."""
    seen = None
    cur = _read_keytrigger()
    if cur:
        seen = cur[1]  # whatever is there at startup counts as already handled
    while True:
        time.sleep(KEYTRIGGER_POLL_S)
        cur = _read_keytrigger()
        if not cur:
            continue
        key, ts = cur
        if ts == seen:
            continue  # no new press
        seen = ts
        # the app's write already refreshed the flag's mtime → evdev sees it via
        # _flag_recent() and stands down (filesystem is the reliable cross-thread channel).
        code = KEY_VOLUMEUP if key == "up" else KEY_VOLUMEDOWN
        _log("VOLKEY", "keytrigger", key)
        _dispatch_key(code, trusted_fg=True)


def _adb_serial() -> str:
    """Serial of a live adb device for the LOW-LATENCY reader path (a direct adb
    connection, no Shizuku relay → no ~11s rish floor). '' when adb isn't connected,
    so the caller falls back to rish (e.g. no Wi-Fi in the car). Only a device showing
    'device' (authorised) counts — 'offline'/'unauthorized' are ignored."""
    try:
        out = subprocess.run([ADB, "devices"], capture_output=True, text=True,
                             timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].strip() == "device":
            return parts[0].strip()
    return ""


def _stream(device: str) -> None:
    """Read raw input_event structs from `device` and dispatch volume-key presses.
    PREFERS adb exec-out (a direct connection — raw write() per event, NO Shizuku
    relay, so a press arrives at once instead of the ~11s rish floor) when an adb
    device is connected; FALLS BACK to rish/Shizuku when adb is down (no Wi-Fi).
    Returns when the reader exits OR after READER_IDLE_RESTART_S of silence."""
    dev = device or "/dev/input/event0"
    serial = _adb_serial()
    if serial:
        cmd = [ADB, "-s", serial, "exec-out", f"dd if={dev} bs={_EV_SIZE} 2>/dev/null"]
    else:
        cmd = ["rish", "-c", f"dd if={dev} bs={_EV_SIZE} 2>/dev/null"]
    _log("VOLKEY", "reader via", "adb" if serial else "rish", dev)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0)
    except (FileNotFoundError, OSError) as e:
        _log("VOLKEY", "reader-spawn-fail", repr(e))
        return
    buf = b""
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            rlist, _, _ = select.select([fd], [], [], READER_IDLE_RESTART_S)
            if not rlist:
                _log("VOLKEY", "reader idle-restart (heal stale link)")
                break
            chunk = os.read(fd, 4096)
            if not chunk:
                break  # reader (dd / rish) exited
            buf += chunk
            while len(buf) >= _EV_SIZE:
                ev, buf = buf[:_EV_SIZE], buf[_EV_SIZE:]
                try:
                    _s, _u, etype, code, value = struct.unpack(_EV_FMT, ev)
                except struct.error:
                    continue
                if etype != EV_KEY or value != PRESS:
                    continue  # release / autorepeat / non-key
                # Shared dispatch: foreground gate + debounce + dedup against the instant
                # accessibility flag path (evdev stands down while flags are flowing). The
                # keys are a GLOBAL remote — read-back/pause work whenever Termux is focused,
                # independent of czytaj on/off (on/off gates only AUTO-reading).
                _dispatch_key(code, trusted_fg=False)
    except OSError:
        pass
    finally:
        try:
            proc.kill()
            proc.wait(timeout=2)   # reap the dd child so it doesn't pile up as <defunct>
        except (OSError, subprocess.TimeoutExpired):
            pass


# ── Bluetooth keep-alive (latency plan 2026-06-15, approach B) ──────────────────
# `termux-media-player play` on a car's Bluetooth A2DP pays ~1-2s to RE-ESTABLISH the
# audio stream when it has gone idle — every read-back. Keeping the stream warm (a
# resident silence) removes that wake. Gated HARD on two things together:
#   1. the car is the ACTIVE A2DP sink right now (CZYTAJ_BT_DEVICE, default 'peugeo'), and
#   2. the user is actively using the tablet to read — Termux foreground OR a recent
#      read-back — so a silent pulse can NEVER yank the car off its own radio while the
#      tablet sits idle (the source-switch problem). Off-car / at home → never runs.
# Reuses the single shared termux-media-player (a real read-back just REPLACES the
# silence, latest-wins) and refreshes PREHEAT_MARKER so the per-read audible wake tone
# (unlock_audio_routing) is skipped while the stream is already warm. Disable with
# CZYTAJ_BT_KEEPALIVE=0. This is a SPIKE: the real BT win must be measured in the car.
BT_KEEPALIVE = os.environ.get("CZYTAJ_BT_KEEPALIVE", "1") != "0"
BT_DEVICE_PAT = os.environ.get("CZYTAJ_BT_DEVICE", "peugeo").lower()
BT_DETECT_TTL_S = 30.0      # cache the ~5s rish A2DP probe — a car link is stable per drive
BT_RECENT_READ_S = 90.0     # treat the user as "actively reading" for this long after a press
KA_SILENCE_S = 60           # length of the staged silent wav (gapless A2DP coverage)
KA_REISSUE_S = 50.0         # re-issue the silence before it ends so coverage never lapses
_bt_cache = {"t": 0.0, "v": False}
_ka_playing = False         # do WE currently have silence on the shared player?
_ka_started = 0.0           # monotonic ts of our last silence (re)issue
_ka_silence_wav = None      # staged Android-readable silence path (generated once)


def _car_connected() -> bool:
    """True iff the configured Bluetooth car is the ACTIVE A2DP sink right now (audio
    routes to the car). Matches the device name on an `Active:` line of
    `dumpsys bluetooth_manager` — a merely BONDED-but-disconnected car still appears in
    the bond table, but only a CONNECTED+active device shows on an `Active: <MAC>:` line,
    so this distinguishes the two. Cached BT_DETECT_TTL_S (the rish probe is ~5s). Fails
    CLOSED so a broken probe never pulses silence into the car."""
    now = time.monotonic()
    if now - _bt_cache["t"] < BT_DETECT_TTL_S:
        return _bt_cache["v"]
    val = False
    # M14: privileged probe via _speak._run_shell (Shizuku-preferred + ADB fallback, one path).
    # grep exits non-zero (→ _run_shell out="") when no Active: line exists (disconnected), so the
    # loop sees nothing and val stays False — same fail-closed behaviour as the old bare rish call.
    _ok, out = _run_shell("dumpsys bluetooth_manager 2>/dev/null | grep -i 'active:'", timeout_s=8.0)
    for line in out.splitlines():
        if BT_DEVICE_PAT in line.lower():   # name on an Active: line ⟹ connected+active
            val = True
            break
    _bt_cache["t"] = now
    _bt_cache["v"] = val
    return val


def _ensure_silence_wav() -> "str | None":
    """Path to a staged, Android-readable silent wav of KA_SILENCE_S seconds (generated
    once). termux-media-player runs OUTSIDE PRoot and can't read PRoot paths, so stage it
    under the Termux-shared cache like the rest of czytaj's audio."""
    global _ka_silence_wav
    if _ka_silence_wav and os.path.isfile(_ka_silence_wav):
        return _ka_silence_wav
    try:
        from piper_stream import _audio_scratch_dir   # reuse the verified shared-readable dir
        d = _audio_scratch_dir()
    except Exception:
        d = None
    if d is None:
        return None
    import wave
    path = os.path.join(str(d), "czytaj-keepalive-silence.wav")
    rate, nframes = 22050, 22050 * KA_SILENCE_S
    try:
        if not (os.path.isfile(path) and os.path.getsize(path) >= nframes):
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(b"\x00\x00" * nframes)
        _ka_silence_wav = path
        return path
    except (OSError, wave.Error):
        return None


def _bt_keepalive() -> None:
    """One keep-alive tick — called from the watcher's idle loop. See the block comment."""
    global _ka_playing, _ka_started
    if not BT_KEEPALIVE:
        return
    now = time.monotonic()
    with _action_lock:
        last_read = _last_read_ts   # M3: snapshot the cross-thread value once (written by the
                                    # read-back dispatch thread); lock held only around the read.
    interacting = _termux_foreground() or (now - last_read) < BT_RECENT_READ_S
    if not interacting or not _car_connected():
        # idle / at home / on the car radio → release our silence so the car keeps its audio
        if _ka_playing and not _czytaj_audio_playing():
            _media("stop")
            _ka_playing = False
        return
    if _czytaj_audio_playing():
        return   # a real read-back/auto-read owns the player now (it replaced our silence)
    # re-issue if we have none, the current clip is about to end, or a read-back interrupted it
    if not ((not _ka_playing) or (now - _ka_started > KA_REISSUE_S) or (last_read > _ka_started)):
        return
    wav = _ensure_silence_wav()
    if not wav:
        return
    try:
        proc = subprocess.Popen(
            ["termux-media-player", "play", wav],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        _track_child(proc)   # M1: reap in the idle loop so the play child doesn't <defunct>
        _ka_playing = True
        _ka_started = now
        try:    # BT is warm now → unlock_audio_routing() skips the audible per-read wake tone
            open(PREHEAT_MARKER, "a").close()
            os.utime(PREHEAT_MARKER, None)
        except OSError:
            pass
        _log("VOLKEY", "bt-keepalive pulse")
    except (FileNotFoundError, OSError) as e:
        _log("VOLKEY", "bt-keepalive-fail", repr(e))


def _on_sigterm(signum, frame):
    # Turn a SIGTERM (toggle.sh teardown) into a clean exit so the finally blocks run:
    # _stream's finally kills the reader, main()'s finally releases the wakelock — else a
    # bare SIGTERM would skip them and leave the CPU pinned awake (battery drain).
    raise SystemExit(0)


def main() -> int:
    lock_fd = _single_instance()
    if lock_fd is None:
        return 0  # another watcher already owns the lock
    signal.signal(signal.SIGTERM, _on_sigterm)
    _log("VOLKEY", "watcher start pid=", os.getpid())
    _keep_daemon_warm(force=True)   # warm the synth daemon now so the FIRST read-back is fast
    # PRIMARY path: poll the accessibility trigger flag in a daemon thread. The Voice Typer
    # service delivers presses here at ~0ms (verified screen-on AND screen-off), so this is
    # the sole key path by default. Daemon so teardown (SIGTERM/lock release) isn't blocked.
    threading.Thread(target=_poll_keytrigger, name="keytrigger", daemon=True).start()
    threading.Thread(target=_serve_bridge, name="bridge", daemon=True).start()
    if not EVDEV_FALLBACK:
        _log("VOLKEY", "evdev reader DISABLED — accessibility is the sole key path")
    # Clear a wakelock a previously-crashed watcher may have left held (SIGKILL skips finally).
    try:
        subprocess.run(["termux-wake-unlock"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=4)
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass
    device = ""
    try:
        while True:
            # Reliable delivery: hold a CPU wakelock while any project is reading so
            # the device can't doze and freeze the Shizuku key-reader. Re-evaluated
            # each loop so it follows a czytaj on→off toggle within a cycle.
            if _reading_on():
                _wake_lock()
                _prewarm_fg()     # M4: keep the FG cache warm so the next read-back press is instant
            else:
                _wake_unlock()
            _keep_daemon_warm()   # re-ensure the daemon stays warm (throttled 60s; self-heals a death)
            _bt_keepalive()       # keep the car's BT A2DP warm while reading in the car (approach B)
            _reap_children()      # M1: reap the periodic Popen children so they don't pile up <defunct>
            if not EVDEV_FALLBACK:
                # accessibility poller (daemon thread) handles keys; the main loop just
                # keeps the wakelock fresh so the device can't doze and freeze the poller.
                time.sleep(IDLE_RECHECK_S)
                continue
            if not _shizuku_ready():
                time.sleep(IDLE_RECHECK_S)
                continue
            if not device:  # discover once, then reuse so stale-reader restarts are cheap
                device = _discover_volume_device()
                _log("VOLKEY", "reading", device or "/dev/input/event0", "(dd binary)")
            start = time.monotonic()
            _stream(device)
            # If the reader died almost instantly the cached device path is likely
            # stale (e.g. event nodes renumbered after a reboot) — re-probe next loop.
            if device and (time.monotonic() - start) < 2.0:
                device = ""
            time.sleep(RESPAWN_DELAY_S)
    finally:
        _wake_unlock()  # never leave the CPU pinned awake after the watcher stops
        _log("VOLKEY", "watcher exit")
        try:
            os.close(lock_fd)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
