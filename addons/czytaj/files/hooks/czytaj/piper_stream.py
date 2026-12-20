#!/usr/bin/env python3
"""Piper neural TTS streaming client.

Reads text from stdin, asks the Piper server (via UNIX socket) to synthesize
straight into a FIFO that paplay is already reading from. This gives
near-real-time playback without intermediate WAV conversion.

Falls back to a one-shot synthesize() of the bundled `piper` binary if the
server is unavailable (e.g. during install before daemon comes up).
"""
from __future__ import annotations

import json
import os
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import czytaj_paths as cz  # noqa: E402  — SSOT for paths/config (audit 2026-06-15)

# Piper install layout + synth defaults from czytaj_paths (S4/S5: were copy-pasted from
# piper_server.py). Wrapped in Path() where this module uses the Path API.
PIPER_HOME = Path(cz.PIPER_HOME)
PIPER_BIN = Path(cz.PIPER_BIN)
PIPER_LIB = Path(cz.PIPER_LIB)
PIPER_ESPEAK = Path(cz.PIPER_ESPEAK)
PIPER_VOICES = Path(cz.PIPER_VOICES)
PIPER_VOICE = cz.PIPER_VOICE
PIPER_SAMPLE_RATE = cz.PIPER_SAMPLE_RATE
VOICE_TYPER_FLAG = cz.VOICE_TYPER_FLAG
VOICE_TYPER_STALE_S = cz.VOICE_TYPER_STALE_S  # keyboard heartbeats ≤1s (now SSOT, was a mirror)


def _vt_recording() -> bool:
    """Voice Typer dictating? Honours the heartbeat-timestamp staleness like
    _speak.is_recording (F27 — kept in sync). Empty/odd flag → treat as recording."""
    try:
        with open(VOICE_TYPER_FLAG) as fh:
            content = fh.read().strip()
    except OSError:
        return False
    if not content:
        return True
    try:
        ts = float(content)
    except ValueError:
        return True
    return (time.time() - ts) <= VOICE_TYPER_STALE_S


_LENGTH_ENSURED = False


def _ensure_voice_length_scale() -> None:
    """F9 (real fix): the piper1-gpl binary has NO --length-scale flag and IGNORES
    the PIPER_LENGTH_SCALE env var — it reads length_scale from the voice's
    .onnx.json. So set inference.length_scale to PIPER_LENGTH_SCALE (default 0.6)
    idempotently, once per process; self-heals if the voice is ever re-downloaded.
    Best-effort: any error leaves the config untouched and never blocks synth."""
    global _LENGTH_ENSURED
    if _LENGTH_ENSURED or cz.is_wilga(PIPER_VOICE):   # Wilga gets its tempo as --speed
        return
    _LENGTH_ENSURED = True
    try:
        target = float(cz.PIPER_LENGTH_SCALE)
        cfg = PIPER_VOICES / f"{PIPER_VOICE}.onnx.json"
        with open(cfg) as fh:
            d = json.load(fh)
        inf = d.get("inference") or {}
        if abs(float(inf.get("length_scale", 1)) - target) > 1e-6:
            inf["length_scale"] = target
            d["inference"] = inf
            tmp = str(cfg) + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(d, fh)
            os.replace(tmp, cfg)
    except Exception:
        pass


PREHEAT_WAV = Path(os.path.dirname(os.path.abspath(__file__))) / "preheat.wav"
SILENT_WAV = Path(os.path.dirname(os.path.abspath(__file__))) / "silent.wav"


PREHEAT_MARKER = Path(cz.PREHEAT_MARKER)
PREHEAT_VALID_S = 60
# FD2: the volume_watcher writes this on a VolumeDown pause (see volume_watcher.py
# KEYPAUSE_STATE). Checked every play cycle as a FAST local pause signal so we freeze the
# play-budget instantly instead of waiting for the ~3s `termux-media-player info` round-trip.
# MUST match volume_watcher.py KEYPAUSE_STATE.
KEYPAUSE_STATE = Path(cz.KEYPAUSE_STATE)
# Heartbeat marker: touched at AUDIO-START and on every play-loop cycle while czytaj audio
# is actually playing, removed at AUDIO-END. volume_watcher reads its mtime to gate the
# lock-screen behaviour (volume keys drive czytaj on a LOCKED screen only while something is
# playing). A SIGKILL'd play stops heartbeating, so the marker goes stale within a few
# seconds. MUST match volume_watcher.py PLAYING_MARKER.
PLAYING_MARKER = Path(cz.PLAYING_MARKER)


def _audio_scratch_dir() -> Path | None:
    """Directory for wavs that termux-media-player (the Android media app,
    running OUTSIDE PRoot) can actually open. PRoot paths like /tmp and /root
    are INVISIBLE to it — that was the silent-TTS bug on the native install:
    piper wrote into a PRoot tempdir and the player got ENOENT. Stage audio
    under the Termux-shared tree (cz.AUDIO_SCRATCH_DIRS) instead."""
    # F11: NO gettempdir fallback — both callers (native mkstemp + _staged_tone)
    # feed termux-media-player, which can't read a PRoot tempdir (ENOENT → silent
    # TTS). "" → None so callers fail loudly instead of staging unplayably.
    d = cz.first_writable_dir(cz.AUDIO_SCRATCH_DIRS, probe=True)
    return Path(d) if d else None


def _staged_tone() -> Path | None:
    """The preheat/silence tone on a path the Android player can read. The
    bundled wavs live inside PRoot (~/.claude/hooks/czytaj/), invisible to
    termux-media-player, so copy once into the shared audio dir."""
    src = PREHEAT_WAV if PREHEAT_WAV.is_file() else SILENT_WAV
    if not src.is_file():
        return None
    d = _audio_scratch_dir()
    if d is None:
        return None  # F11: no Android-readable dir → skip preheat (never stage a PRoot path)
    try:
        dst = d / src.name
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            import shutil
            shutil.copy2(src, dst)
        return dst
    except OSError:
        return None  # F11: was `return src` (a PRoot path the player can't open → ENOENT)


def unlock_audio_routing() -> None:
    """Spotify-style audio routing unlock for Android Auto / Bluetooth.
    Plays an audible ~0.8s 80Hz tone via termux-media-player to wake Android
    MediaSession routing. Cached: skip if already done within last 60s
    (prevents preheat queue stacking when many hooks fire in quick succession).
    Also runs `stop` first to clear any leftover queued playback."""
    try:
        last = PREHEAT_MARKER.stat().st_mtime
        if time.time() - last < PREHEAT_VALID_S:
            return
    except OSError:
        pass
    tone = _staged_tone()  # shared-readable copy; PRoot paths are invisible to the player
    if tone is None or not tone.is_file():
        return
    try:
        subprocess.run(
            ["termux-media-player", "stop"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=0.4,   # was 1s — clearing leftover playback; the tone play below replaces
        )                  # it anyway, so don't burn up to a full second waiting on `stop`.
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    try:
        subprocess.Popen(
            ["termux-media-player", "play", str(tone)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        # was 0.9s — just enough for the tone to start and wake BT/Android Auto routing;
        # the tone keeps playing (Popen) and the real message replaces it right after.
        time.sleep(0.3)
        try:
            PREHEAT_MARKER.touch()
        except OSError:
            pass
    except FileNotFoundError:
        pass


def watch_and_kill(proc: subprocess.Popen, fifo: Path | None,
                   stop_event: threading.Event) -> None:
    """Kill paplay (and unlink FIFO so the daemon's pending write fails fast
    with EPIPE) the moment Voice Typer starts recording."""
    while not stop_event.is_set():
        if proc.poll() is not None:
            return
        if _vt_recording():  # F10/F27: heartbeat-aware, not bare presence
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            if fifo is not None:
                try:
                    fifo.unlink()
                except OSError:
                    pass
            return
        stop_event.wait(0.15)


_window_voice = {"v": None}


def set_window_voice(voice: str) -> None:
    """In-process callers (precache_turn) say which window's voice; "" = the chosen one."""
    _window_voice["v"] = voice or ""


def window_voice() -> str:
    """This read's voice (2026-12-20, a voice per window): CZYTAJ_VOICE when the caller set it, else
    the window of CZYTAJ_TID (the transcript's file name, set by _speak); "" = the chosen voice.
    Looked up once per process."""
    if _window_voice["v"] is None:
        v = os.environ.get("CZYTAJ_VOICE", "")
        if not v:
            v = cz.window_voice(os.environ.get("CZYTAJ_TID", ""))
        _window_voice["v"] = v if cz.is_wilga(v) else ""
    return _window_voice["v"]


def synthesize_one_shot(text: str, out_wav: Path) -> bool:
    """Run the bundled `piper` CLI directly. Used only when the server is
    unavailable (fallback path)."""
    env = os.environ.copy()
    raw_path = out_wav.with_suffix(".raw")
    if cz.is_wilga(PIPER_VOICE):   # 2026-12-05: Wilga one-shot (its venv, no piper libs in the path)
        cmd = cz.wilga_cmd(window_voice() or PIPER_VOICE, once=str(raw_path))
    else:
        env["LD_LIBRARY_PATH"] = f"{PIPER_LIB}:{env.get('LD_LIBRARY_PATH', '')}"
        env["ESPEAK_DATA_PATH"] = str(PIPER_ESPEAK)
        env["PIPER_VOICE_PATH"] = str(PIPER_VOICES)
        env["PIPER_LENGTH_SCALE"] = cz.PIPER_LENGTH_SCALE
        cmd = [str(PIPER_BIN), "-m", PIPER_VOICE, "-f", str(raw_path)]
    try:
        _ensure_voice_length_scale()  # F9: tempo lives in the voice .onnx.json (no-op for Wilga)
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        if proc.returncode != 0 or not raw_path.exists():
            _log("SYNTH-FAIL rc=", proc.returncode, "stderr=",
                 (proc.stderr or b"").decode("utf-8", "replace")[-200:])
            return False
        with open(raw_path, "rb") as f:
            raw = f.read()
        n = len(raw) // 4
        if n == 0:
            return False
        floats = struct.unpack(f"<{n}f", raw[:n * 4])   # slice: a truncated/odd tail must not raise struct.error
        shorts = struct.pack(
            f"<{n}h",
            *(max(-32767, min(32767, int(x * 32767))) for x in floats),
        )
        with wave.open(str(out_wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(PIPER_SAMPLE_RATE)
            w.writeframes(shorts)
        return True
    except (subprocess.TimeoutExpired, OSError, struct.error) as exc:
        _log("SYNTH-FAIL exception:", exc)
        return False
    finally:
        try:
            raw_path.unlink()
        except OSError:
            pass


# Long replies are spoken in CHUNKS (Kamil 2026-10-12): one synth call for a whole long reply
# delayed the first word by ~30s and hit the daemon's 40s read timeout, so speech was capped at
# 2000 chars. A short first chunk starts fast; the rest synthesize while it plays (synth is ~4x
# faster than speech).
CHUNK_FIRST = 300    # first chunk: ~4s to synthesize → audio starts quickly
CHUNK_SIZE = 900     # later chunks: well under the daemon's 40s read timeout
CHUNK_LONG = 1200    # texts longer than this are chunked

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def _split_words(s: str, limit: int) -> list[str]:
    """Split [s] on spaces into pieces ≤ [limit] (a single longer word is cut hard)."""
    parts: list[str] = []
    cur = ""
    for w in s.split(" "):
        while len(w) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(w[:limit])
            w = w[limit:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= limit:
            cur += " " + w
        else:
            parts.append(cur)
            cur = w
    if cur:
        parts.append(cur)
    return parts


def split_for_speech(text: str, first: int = CHUNK_FIRST, size: int = CHUNK_SIZE) -> list[str]:
    """Sentence chunks: the first ≤ [first] chars, the rest ≤ [size]. Words are never cut (a
    sentence longer than the limit splits on spaces). " ".join(chunks) == the whitespace-
    normalized text."""
    text = " ".join(text.split())
    chunks: list[str] = []
    cur = ""
    for sentence in _SENTENCE_END.split(text):
        if not sentence:
            continue
        limit = first if not chunks else size
        if cur and len(cur) + 1 + len(sentence) <= limit:
            cur += " " + sentence
            continue
        if cur:
            chunks.append(cur)
            cur = ""
            limit = size
        if len(sentence) <= limit:
            cur = sentence
        else:
            parts = _split_words(sentence, limit)
            chunks.extend(parts[:-1])
            cur = parts[-1]
    if cur:
        chunks.append(cur)
    return chunks


def _join_wavs(parts: list[Path], out_wav: Path) -> bool:
    """Concatenate same-format wavs into [out_wav]."""
    try:
        with wave.open(str(parts[0]), "rb") as w0:
            params = w0.getparams()
        with wave.open(str(out_wav), "wb") as out:
            out.setnchannels(params.nchannels)
            out.setsampwidth(params.sampwidth)
            out.setframerate(params.framerate)
            for p in parts:
                with wave.open(str(p), "rb") as w:
                    out.writeframes(w.readframes(w.getnframes()))
        return True
    except (wave.Error, OSError, IndexError) as exc:
        _log("JOIN-FAIL", exc)
        return False


def synthesize_long(text: str, out_wav: Path, synth=None, size: int = CHUNK_SIZE) -> bool:
    """A long text → ONE wav, synthesized chunk by chunk (each well under the daemon timeout),
    so the read-back cache holds the whole message. [synth] is injectable for the selftest."""
    synth = synth or synthesize_warm
    parts: list[Path] = []
    try:
        for i, chunk in enumerate(split_for_speech(text, size=size)):
            part = out_wav.with_name(f"{out_wav.name}.part{i}.wav")
            parts.append(part)
            if not synth(chunk, part):
                return False
        return bool(parts) and _join_wavs(parts, out_wav)
    finally:
        for p in parts:
            try:
                p.unlink()
            except OSError:
                pass


def synthesize_warm(text: str, out_wav: Path, bg: bool = False) -> bool:
    if bg:   # background (precache): yields to live reads, in short pieces — a piece already being
        #      synthesized can't be interrupted, so its length is how long a live read may still wait
        if len(text) > CHUNK_FIRST:
            return synthesize_long(text, out_wav, size=CHUNK_FIRST,
                                   synth=lambda c, p: _synthesize_warm_one(c, p, bg=True))
        return _synthesize_warm_one(text, out_wav, bg=True)
    if len(text) > CHUNK_LONG:   # one call would hit the 40s daemon timeout → chunk it
        return synthesize_long(text, out_wav)
    return _synthesize_warm_one(text, out_wav)


def _synthesize_warm_one(text: str, out_wav: Path, bg: bool = False) -> bool:
    """Synthesise `text` to a playable 16-bit wav via the WARM piper daemon (model
    already loaded → ~0.7s, NO per-call cold start). The daemon emits raw float32, so
    convert it to wav exactly like synthesize_one_shot. Falls back to the cold one-shot
    binary if the daemon is unavailable — so callers always get a wav. Background (bg, precache)
    never does: several cold one-shots at once took the whole CPU, a live read's first chunk
    took 49 s and its play timed out (2026-11-25) — a precache just gives up (best-effort)."""
    def cold() -> bool:
        return False if bg else synthesize_one_shot(text, out_wav)
    try:
        from piper_server import speak_raw, ensure_running
        if not ensure_running():
            return cold()
    except Exception:
        return cold()
    _ensure_voice_length_scale()   # F9: keep length_scale patched in the voice .onnx.json on
    #                                the WARM path too, else a re-downloaded voice loses the tempo fix
    raw_path = out_wav.with_suffix(".srv.raw")
    try:
        rate = speak_raw(text, raw_path, bg=bg, voice=window_voice())
    except Exception:
        rate = None
    try:
        if not rate or not raw_path.exists():
            return cold()
        with open(raw_path, "rb") as f:
            raw = f.read()
        n = len(raw) // 4
        if n == 0:
            return cold()
        floats = struct.unpack(f"<{n}f", raw[:n * 4])   # slice: a truncated/odd tail must not raise struct.error
        shorts = struct.pack(
            f"<{n}h",
            *(max(-32767, min(32767, int(x * 32767))) for x in floats),
        )
        with wave.open(str(out_wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(int(rate))
            w.writeframes(shorts)
        return True
    except Exception as exc:
        _log("WARM-SYNTH-FAIL", exc)
        return cold()
    finally:
        try:
            raw_path.unlink()
        except OSError:
            pass


_PULSE_CACHE: "bool | None" = None


def _pulse_available() -> bool:
    """Is a PulseAudio server reachable? The old Termux-app install had one;
    native PRoot/Debian has none (no pulse/ALSA/pipewire) — only the Termux:API
    bridge. `pactl info` returncode 0 = server up. Any failure -> unavailable.
    Memoized for the process lifetime — pulse never appears mid-process on this device,
    and this is called 2-3× per synth (each a ~50-150ms `pactl info` fork)."""
    global _PULSE_CACHE
    if _PULSE_CACHE is not None:
        return _PULSE_CACHE
    try:
        r = subprocess.run(
            ["pactl", "info"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )
        _PULSE_CACHE = (r.returncode == 0)
    except (OSError, subprocess.SubprocessError):
        _PULSE_CACHE = False
    return _PULSE_CACHE


def _wav_duration_s(audio: Path) -> float:
    """Length of a wav in seconds; 0 on any error (best-effort poll bound)."""
    try:
        with wave.open(str(audio), "rb") as wf:
            rate = wf.getframerate() or PIPER_SAMPLE_RATE
            return wf.getnframes() / float(rate) if rate else 0.0
    except (wave.Error, OSError):
        return 0.0


def _play_via_termux_blocking(audio: Path) -> None:
    """Play a wav through termux-media-player (Termux:API -> Android
    MediaPlayer) and BLOCK until it finishes. This is the ONLY working route on
    native PRoot Debian and keeps playing with the screen off / phone locked.
    termux-media-player returns immediately, so poll `info` until not Playing
    (bounded by wav duration) to preserve the one-utterance-at-a-time contract
    and stop the caller from deleting the temp wav mid-playback. Raw float32
    can't be fed to MediaPlayer, so this path is wav-only."""
    try:
        subprocess.run(
            ["termux-media-player", "play", str(audio)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # F13: don't swallow a missing/broken termux-media-player silently —
        # the Termux bridge is intermittently "command not found" on PRoot.
        _log("PLAY-FAIL termux-media-player:", exc)
        return
    # The play command has fired and returned → audible playback is starting NOW. Logged
    # AFTER the command (so the log write can't delay the sound), giving the true
    # press→audio latency when diffed against the keytrigger timestamp.
    _log("AUDIO-START")
    try:  # a real message play just woke BT/Android Auto routing → refresh the marker so a
        PREHEAT_MARKER.touch()  # consecutive read within PREHEAT_VALID_S skips the ~0.7s wake tone
    except OSError:
        pass
    try:
        PLAYING_MARKER.touch()  # signal "czytaj audio playing now" for the watcher's lock-screen gate
    except OSError:
        pass
    try:   # the keyboard's "press heard, still synthesizing" dot goes out at this moment (/started)
        Path(cz.AUDIO_START_STAMP).touch()
    except OSError:
        pass
    # Pause-aware poll. VolumeDown pauses via termux-media-player, flipping `info`
    # to "Paused" — that must NOT read as "finished" (else we'd release the channel
    # + delete the wav, and resume would break). While paused we keep holding and
    # FREEZE the play-budget so a long pause can't trip the duration deadline; a
    # hard cap bounds a pause the user never resumes.
    play_budget = _wav_duration_s(audio) + 3.0
    hard_cap = time.monotonic() + 1800.0
    last = time.monotonic()
    time.sleep(0.3)  # let `info` flip to Playing before we poll
    while time.monotonic() < hard_cap:
        try:
            PLAYING_MARKER.touch()  # heartbeat — a SIGKILL'd play stops touching → marker goes stale in ~6s
        except OSError:
            pass
        # Voice Typer started dictation → stop talking over the user at once.
        if _vt_recording():  # F10/F27: heartbeat-aware, not bare presence
            try:
                subprocess.run(
                    ["termux-media-player", "stop"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            break
        # FD2: fast local pause signal (the watcher's VolumeDown marker) — freeze the
        # play-budget WITHOUT a ~3s `termux-media-player info` round-trip, so a pause is
        # honored instantly and we stop hammering `info` while the user is paused.
        if KEYPAUSE_STATE.exists():
            last = time.monotonic()
            time.sleep(0.3)
            continue
        # `info` takes ~4 s idle and 6-7 s while a synth runs (2026-11-26): an unanswered or unclear
        # poll is NOT "finished" — it dropped the rest of a read after a half / a third. Only the
        # player saying it has no track ends the play early; otherwise the wav's length bounds it.
        try:
            r = subprocess.run(
                ["termux-media-player", "info"],
                capture_output=True, text=True, timeout=10,
            )
            out = r.stdout or ""
        except (OSError, subprocess.SubprocessError):
            out = ""
        now = time.monotonic()
        if "Paused" in out:
            last = now          # freeze the budget while paused (VolumeDown)
            time.sleep(0.3)
            continue
        if "No track" in out:
            break               # finished or stopped
        if "Playing" not in out:
            _log("PLAY-POLL unanswered", repr(out[:40]))
        play_budget -= now - last
        last = now
        if play_budget <= 0:
            break
        time.sleep(0.3)
    _log("AUDIO-END")  # playback finished/stopped — diff vs AUDIO-START = play duration
    try:
        PLAYING_MARKER.unlink()  # clean finish → clear the playing signal at once (don't wait for staleness)
    except OSError:
        pass


def play_blocking(audio: Path, raw_rate: int | None = None) -> None:
    """Block until playback finishes. Uses paplay when a PulseAudio server is
    up (old Termux-app install; supports the raw float32 stream path), else
    falls back to termux-media-player (native PRoot). The Termux path needs a
    real wav file — raw float32 isn't playable there, so raw_rate audio only
    plays when pulse is present."""
    if not _pulse_available():
        if raw_rate is None:
            _play_via_termux_blocking(audio)
        # raw float32 + no pulse: nothing can play it; caller's wav fallback
        # (synthesize_one_shot -> play_blocking(wav)) covers the native path.
        return
    try:
        if raw_rate:
            subprocess.run(
                [
                    "paplay", "--raw",
                    f"--rate={raw_rate}",
                    "--channels=1",
                    "--format=float32le",
                    str(audio),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        else:
            subprocess.run(
                ["paplay", str(audio)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return


def _log(*parts: object) -> None:
    try:
        with open(cz.LOG_FILE, "a") as f:
            ts = time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"
            f.write(f"{ts} pid={os.getpid()} STREAM {' '.join(str(p) for p in parts)}\n")
    except OSError:
        pass


# ── F3/F6/F7: cross-window channel reservation (native single-player only) ──
# The native route shares ONE Android MediaPlayer across all windows, so a
# background pane's `play` would cut off the active pane. This advisory state
# (NOT a held lock — see audit RR-3) lets the active pane have priority and a
# background pane yield while the channel is busy. FAIL-OPEN: any uncertainty
# resolves to "play", so the worst case is the old behaviour, never silence.
CHANNEL_FILE = cz.CHANNEL_FILE
CHANNEL_STALE_S = 30.0  # a claim older than this is ignored (crashed/killed owner)


def _read_channel():
    """(end_ts, owner, priority, claim_ts) or None. None on any error (fail-open)."""
    try:
        with open(CHANNEL_FILE) as f:
            p = f.read().split()
        return float(p[0]), p[1], p[2], float(p[3])
    except (OSError, ValueError, IndexError):
        return None


def _write_channel(end_ts: float, owner: str, priority: str) -> None:
    tmp = CHANNEL_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(f"{end_ts} {owner or 'pane'} {priority} {time.time()}")
        os.replace(tmp, CHANNEL_FILE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _reserve_channel(wav: Path) -> None:
    """Cross-window QUEUE on the shared single Android player: if ANOTHER window
    currently owns the channel, WAIT until its utterance ends, then claim+play — so
    two windows with czytaj on read one-after-another and never cut each other.
    The SAME window never waits (a newer utterance just replaces its own previous
    via termux-media-player's single-player play = latest-wins within a window).
    FAIL-OPEN: unreadable channel / 45s cap → play anyway (never block into silence)."""
    owner = os.environ.get("CZYTAJ_TID", "") or "pane"
    try:
        dur = _wav_duration_s(wav)
    except Exception:
        dur = 0.0
    dur = dur if dur > 0 else 8.0
    deadline = time.time() + 45.0   # hard cap so one window can't wedge another forever
    while time.time() < deadline:
        ch = _read_channel()
        if ch is None:
            break                                    # free
        c_end, c_owner, _c_prio, c_claim = ch
        now = time.time()
        if c_owner == owner or now >= c_end or (now - c_claim) > CHANNEL_STALE_S:
            break                                    # mine (replace) / expired / stale
        time.sleep(0.3)                              # ANOTHER window busy → queue (wait)
    _write_channel(time.time() + dur + 1.0, owner, "active")


def _prune_scratch(max_age_s: float = 120.0) -> None:
    """F34: remove tmp*.wav left in the scratch dir by a SIGKILL'd piper_stream
    (pkill -9 bypasses the finally-unlink). Only tmp*.wav — never the persistent
    preheat/silent tones."""
    d = _audio_scratch_dir()
    if d is None:
        return
    try:
        now = time.time()
        for pat in ("tmp*.wav", "*.raw", "*.srv.raw"):   # also reap raw intermediates a
            for p in d.glob(pat):                        # SIGKILL'd synth left behind
                try:
                    if now - p.stat().st_mtime > max_age_s:
                        p.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _play_cached_wav(path: str) -> int:
    """Play a PRE-SYNTHESISED wav (read-back CACHE HIT) — no synthesis, instant start.
    Reuses the normal playback path (pause-aware poll, Voice-Typer interrupt, cross-window
    channel reservation) but does NOT delete the file — it is the persistent read-back cache."""
    p = Path(path)
    if not p.is_file():
        _log("PLAYWAV-MISSING", path)
        return 3
    _log("PLAYWAV len=", p.stat().st_size, "name=", p.name)
    _prune_scratch()
    if not _pulse_available():
        _reserve_channel(p)   # cross-window QUEUE on the shared player (same as synth path)
    # C1 (audit 2026-06-15): do NOT play the audible wake-tone prelude on the cache-HIT path.
    # unlock_audio_routing() costs ~0.7s (stop + tone + sleep + a duplicate play fork) whenever
    # PREHEAT_MARKER is stale (>60s) — exactly the common cold first-press at home/on a speaker —
    # and play_blocking(p) below already wakes BT/MediaSession routing (it is the SAME
    # termux-media-player play call as the tone). So the tone was pure pre-audio latency on a HIT.
    # In-car the keepalive keeps PREHEAT_MARKER fresh, so unlock_audio_routing was already a no-op
    # there; this only removes the stale-marker tone on the cold at-home HIT.
    play_blocking(p)
    return 0


def _save_readback(src: Path) -> None:
    """Hard-link (or copy) a finished wav to the read-back cache path _speak precomputed
    (CZYTAJ_SAVE_WAV), atomically — a later VolumeUp on this message is then a cache HIT."""
    save = os.environ.get("CZYTAJ_SAVE_WAV", "")
    if not save:
        return
    tmp = f"{save}.{os.getpid()}.tmp"
    try:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        try:
            os.link(str(src), tmp)
        except OSError:
            import shutil
            shutil.copyfile(str(src), tmp)
        os.replace(tmp, save)
        _log("CACHED-READBACK", os.path.basename(save))
    except OSError as e:
        _log("CACHE-SAVE-FAIL", repr(e))


def _play_chunked(text: str, scratch: Path) -> int:
    """A long reply: chunk 1 plays while the rest synthesizes in a background thread; chunks play
    back to back. If playback is cut short (VolumeDown stop, a newer read, dictation) the rest is
    dropped. Once every chunk exists, they are joined into one wav for the read-back cache."""
    chunks = split_for_speech(text)
    _log("CHUNKED n=", len(chunks), "len=", len(text))
    ready: "queue.Queue[Path | None]" = queue.Queue()
    stop = threading.Event()
    parts: list[Path] = []
    t0 = time.monotonic()

    def produce() -> None:
        for i, chunk in enumerate(chunks):
            if stop.is_set():
                break
            fd, name = tempfile.mkstemp(suffix=".wav", dir=str(scratch))
            os.close(fd)
            part = Path(name)
            parts.append(part)
            if not synthesize_warm(chunk, part):
                _log("CHUNK-SYNTH-FAIL", i)
                ready.put(None)
                return
            if i == 0:
                _log(f"SYNTH-DONE +{time.monotonic() - t0:.2f}s (first chunk)")
            ready.put(part)
        if not stop.is_set() and len(parts) == len(chunks):
            fd, name = tempfile.mkstemp(suffix=".wav", dir=str(scratch))
            os.close(fd)
            whole = Path(name)
            try:
                if _join_wavs(parts, whole):
                    _save_readback(whole)
            finally:
                try:
                    whole.unlink()
                except OSError:
                    pass

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    played = 0
    try:
        for i in range(len(chunks)):
            try:
                part = ready.get(timeout=120)
            except queue.Empty:
                _log("CHUNK-TIMEOUT", i)
                break
            if part is None:
                break
            _reserve_channel(part)   # same owner → no wait; keeps other windows queued behind us
            if i == 0:
                # No unlock_audio_routing() here: its fire-and-forget tone `play` reached the player
                # AFTER this chunk's (~2 s per call, no ordering) and replaced it (2026-11-20). The
                # chunk's own play wakes routing, as on the cache-HIT path (C1).
                _log(f"CHANNEL-OK +{time.monotonic() - t0:.2f}s")
            dur = _wav_duration_s(part)
            started = time.monotonic()
            play_blocking(part)
            played += 1
            # Stopped early (VolumeDown stop / newer read / dictation) → don't start the next one.
            # A pause freezes nothing here but only makes the play LONGER, so it never trips this.
            if _vt_recording() or (dur > 3.0 and time.monotonic() - started < dur - 2.0):
                _log("CHUNKED interrupted after", played, "of", len(chunks))
                break
            if played < len(chunks):   # silence until the next chunk sounds: the keyboard shows its dot
                try:                   # (Kamil 2026-11-25); the next AUDIO-START ends it
                    Path(cz.AUDIO_GAP_STAMP).touch()
                except OSError:
                    pass
        else:
            _log("CHUNKED done", played, "of", len(chunks))
        return 0 if played else 1
    finally:
        # A read that played to the end lets the producer finish caching the whole message (it was
        # stopped right after the last chunk's synth, racing its join+save: no cache, selftest §15).
        if played < len(chunks):
            stop.set()
        producer.join(timeout=1 if stop.is_set() else 30)
        for p in parts:
            try:
                p.unlink()
            except OSError:
                pass


def synth_chunks_to_dir(text: str, d: Path) -> int:
    """Keyboard-played read (2026-12-06): every termux-media-player call takes 3-7 s from PRoot
    and its `stop` raced the keyboard's own player (two reads at once). Now a key-press read is
    synthesized here chunk by chunk into [d] (part-000.wav, part-001.wav, …; `total` first,
    `failed` on error) and the keyboard fetches and plays them itself. Once all exist they are
    joined into the read-back cache (CZYTAJ_SAVE_WAV) like a Termux-played read."""
    chunks = split_for_speech(text)
    (d / "total").write_text(str(len(chunks)))
    _log("KB-CHUNKS n=", len(chunks), "len=", len(text))
    t0 = time.monotonic()
    parts: list[Path] = []
    for i, chunk in enumerate(chunks):
        tmp = d / f".part-{i:03d}.tmp.wav"
        if not synthesize_warm(chunk, tmp):
            _log("KB-CHUNK-SYNTH-FAIL", i)
            (d / "failed").touch()
            return 1
        part = d / f"part-{i:03d}.wav"
        os.replace(tmp, part)
        parts.append(part)
        if i == 0:
            _log(f"SYNTH-DONE +{time.monotonic() - t0:.2f}s (first chunk, keyboard plays)")
    whole = d / ".whole.wav"
    if _join_wavs(parts, whole):
        _save_readback(whole)
        try:
            whole.unlink()
        except OSError:
            pass
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--synth-chunks"] and len(sys.argv) > 2:
        text = sys.stdin.buffer.read().decode("utf-8", "replace").replace("\n", " ").strip()
        return synth_chunks_to_dir(text, Path(sys.argv[2])) if text else 1
    # Voice sample for the keyboard's Czytanie tab (2026-12-05): `--synth-to OUT.wav` < text — a
    # one-shot synth with the voice/tempo from the env (PIPER_VOICE, PIPER_LENGTH_SCALE), no playing.
    # One-shot on purpose: the warm daemon holds the CHOSEN voice and must not be swapped for a preview.
    if sys.argv[1:2] == ["--synth-to"] and len(sys.argv) > 2:
        text = sys.stdin.buffer.read().decode("utf-8", "replace").replace("\n", " ").strip()
        return 0 if text and synthesize_one_shot(text, Path(sys.argv[2])) else 1
    # Read-back CACHE HIT: a pre-synthesised wav path is handed in via env — skip synth
    # entirely and just play it (instant). stdin is /dev/null in this mode.
    play_wav = os.environ.get("CZYTAJ_PLAY_WAV", "")
    if play_wav:
        return _play_cached_wav(play_wav)
    # F23: decode stdin explicitly as UTF-8 (the writer pins utf-8). sys.stdin.read()
    # uses the process locale and crashes on Polish diacritics under LANG=C/POSIX.
    # F31: collapse newlines like the daemon path so both synth routes are consistent.
    text = sys.stdin.buffer.read().decode("utf-8", "replace").replace("\n", " ").strip()
    if not text:
        _log("EXIT empty-text")
        return 0
    _log("ENTER len=", len(text), "first40=", repr(text[:40]))

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from piper_server import speak_raw as server_speak_raw, ensure_running
    except ImportError:
        server_speak_raw = None
        ensure_running = None

    # Audio backend: the server-FIFO + raw streaming paths both feed paplay,
    # which needs a PulseAudio server. Native PRoot/Debian has none, so when
    # pulse is absent skip straight to file synth + termux-media-player.
    pulse = _pulse_available()

    with tempfile.TemporaryDirectory(prefix="piper-single-") as td:
        if pulse and server_speak_raw is not None and ensure_running is not None and ensure_running():
            fifo = Path(td) / "stream.fifo"
            try:
                os.mkfifo(str(fifo))
            except OSError:
                fifo = None
            if fifo is not None:
                unlock_audio_routing()
                paplay = subprocess.Popen(
                    [
                        "paplay", "--raw",
                        f"--rate={PIPER_SAMPLE_RATE}",
                        "--channels=1",
                        "--format=float32le",
                        "--latency-msec=50",
                        str(fifo),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                stop_event = threading.Event()
                watcher = threading.Thread(
                    target=watch_and_kill, args=(paplay, fifo, stop_event), daemon=True
                )
                watcher.start()
                got_rate = None
                try:
                    got_rate = server_speak_raw(text, fifo, voice=window_voice())
                finally:
                    if not got_rate:
                        try:
                            with open(str(fifo), "wb"):
                                pass
                        except OSError:
                            pass
                    try:
                        paplay.wait(timeout=120)
                    except subprocess.TimeoutExpired:
                        try:
                            paplay.kill()
                        except ProcessLookupError:
                            pass
                        try:
                            paplay.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                    stop_event.set()
                    watcher.join(timeout=1)
                if got_rate:
                    return 0

        if pulse and server_speak_raw is not None and ensure_running is not None:
            out = Path(td) / "out.raw"
            rate = server_speak_raw(text, out, voice=window_voice())
            if rate:
                unlock_audio_routing()
                play_blocking(out, raw_rate=rate)
                return 0

        if not PIPER_BIN.exists():
            return 2
        # paplay (inside PRoot) can read PRoot paths, so the fast tempdir is
        # fine when pulse is up. termux-media-player (Android, outside PRoot)
        # CANNOT — on the native path the wav must live in the Termux-shared
        # tree or the player gets ENOENT and nothing is heard.
        if pulse:
            wav = Path(td) / "out.wav"
            if synthesize_one_shot(text, wav):
                unlock_audio_routing()
                play_blocking(wav)
                return 0
            return 1
        scratch = _audio_scratch_dir()
        if scratch is None:
            _log("EXIT no-android-readable-scratch")  # F11: don't stage a PRoot path
            return 3
        _prune_scratch()  # F34: clear tmp*.wav leaked by a SIGKILL'd prior run
        if len(text) > CHUNK_LONG:
            return _play_chunked(text, scratch)
        fd, name = tempfile.mkstemp(suffix=".wav", dir=str(scratch))
        os.close(fd)
        wav = Path(name)
        _t0 = time.monotonic()
        try:
            if synthesize_warm(text, wav):   # warm daemon (~0.7s) → wav; cold fallback inside
                _log(f"SYNTH-DONE +{time.monotonic() - _t0:.2f}s")   # how long synth took
                # Auto-read populates the read-back cache here: COPY the just-synthesized
                # wav to the path _speak precomputed (sha1 of the raw last turn) so a later
                # VolumeUp on this message is an INSTANT cache HIT instead of a re-synth.
                # Copy, not move — we still play `wav` below. Best-effort; never blocks audio.
                # FD5: hardlink (instant, same FS) so the populate completes before a
                # supersede-kill can interrupt it — see _save_readback.
                _save_readback(wav)
                # Cross-window QUEUE: wait here until no OTHER window owns the shared
                # player, then claim it. Same window / free channel → no wait.
                _reserve_channel(wav)
                _log(f"CHANNEL-OK +{time.monotonic() - _t0:.2f}s")   # + any channel-queue wait
                # No wake tone: it raced this play on the shared player and cut the message (see _play_chunked).
                play_blocking(wav)  # blocks until done, then we delete
                return 0
            return 1
        finally:
            try:
                wav.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "warmup":
        # FD1: prime the session at /czytaj ON so the FIRST read-back isn't a cold JIT
        # inference + a routing-wake tone. (1) Synthesize a throwaway through the warm
        # daemon to exercise the ONNX inference graph (silent — never played, temp unlinked).
        # (2) Fire unlock_audio_routing once to wake BT/Android-Auto routing and set
        # PREHEAT_MARKER, so the user's first VolumeUp within the marker window skips the
        # tone prelude entirely. Both best-effort; warmup runs detached so toggle returns now.
        try:
            _scratch = _audio_scratch_dir()
            if _scratch is not None:
                _fd, _name = tempfile.mkstemp(suffix=".wav", dir=str(_scratch))
                os.close(_fd)
                _w = Path(_name)
                try:
                    synthesize_warm("gotowe", _w)
                finally:
                    try:
                        _w.unlink()
                    except OSError:
                        pass
        except Exception:
            pass
        try:
            unlock_audio_routing()
        except Exception:
            pass
        sys.exit(0)
    sys.exit(main())
