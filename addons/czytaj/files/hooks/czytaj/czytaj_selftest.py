#!/usr/bin/env python3
"""czytaj canary / self-test — empirical verification net for the SSOT refactor (2026-06-15).

czytaj has no unit tests; this is the net. It runs against ITS OWN directory, so
`python3 czytaj_selftest.py` checks the repo copy and, after install,
`python3 ~/.claude/hooks/czytaj/czytaj_selftest.py` checks the LIVE runtime.

Checks:
  1. every czytaj python module imports cleanly
  2. czytaj_paths values are well-formed
  3. SHELL<->PYTHON parity (the S2/S3 drift guard): czytaj-env.sh czytaj_project_key equals
     czytaj_paths.project_key, and CZYTAJ_RUN_DIR/CZYTAJ_FLAG_DIR equal the python values
  4. the gate hooks (stop.py, pre-tool-use.py) run with a fake OFF stdin and exit 0 cleanly
  5. bash -n on every shell script

Exit 0 = all green; non-zero = a check failed (printed). This is intentionally a RUNTIME
canary (catches the str/Path + cross-language key drift that has no compile-time signal).
"""
import hashlib
import json
import os
import subprocess
import time
import sys

HOOK_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HOOK_DIR)
FAILS = []


def check(name, ok, detail=""):
    print(f"  [{'OK' if ok else 'XX'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


# 1. imports -----------------------------------------------------------------
try:
    import czytaj_paths as cz
    import _speak  # noqa: F401
    import piper_server  # noqa: F401
    import piper_stream  # noqa: F401
    import volume_watcher  # noqa: F401
    check("python modules import", True, "czytaj_paths/_speak/piper_server/piper_stream/volume_watcher")
except Exception as e:  # pragma: no cover
    check("python modules import", False, repr(e))
    print("\nSELFTEST FAILED: imports broken — aborting")
    sys.exit(1)

# 2. czytaj_paths well-formed ------------------------------------------------
home = os.path.expanduser("~")
check("czytaj_paths values well-formed",
      bool(cz.FLAG_DIR.startswith(home) and cz.RUN_DIR and cz.LOG_FILE.startswith(home)
           and cz.PIPER_VOICE and cz.PIPER_SAMPLE_RATE > 0 and cz.PIPER_LENGTH_SCALE),
      f"FLAG_DIR={cz.FLAG_DIR} RUN_DIR={cz.RUN_DIR} voice={cz.PIPER_VOICE} rate={cz.PIPER_SAMPLE_RATE}")

# 2b. the server socket path fits AF_UNIX on the HOST (2026-11-04) -----------
# PRoot binds a guest socket at <rootfs><path>; past the 108-byte sun_path limit it keeps the
# socket private to ONE PRoot instance — every tmux window is its own instance, so a server
# started from one window was "alive but unreachable" from the others and each respawned it.
_rootfs = os.path.dirname(os.environ.get("PROOT_L2S_DIR", "")) if os.environ.get("PROOT_L2S_DIR") else ""
check("server socket path fits AF_UNIX on the host",
      len(_rootfs) + len(cz.SOCKET_PATH) < 108,
      f"host path {len(_rootfs) + len(cz.SOCKET_PATH)} chars (rootfs {len(_rootfs)} + {cz.SOCKET_PATH})")

# 3. shell<->python parity (the SSOT drift guard) ----------------------------
env_sh = os.path.join(HOOK_DIR, "czytaj-env.sh")
if os.path.isfile(env_sh):
    for d in ("/root/projekty/KFG-Addons", home, "/tmp"):
        if not os.path.isdir(d):
            continue
        try:
            shell = subprocess.run(
                ["bash", "-c", f'source "{env_sh}"; czytaj_project_key "$1"', "_", d],
                capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception as e:
            shell = f"<err {e}>"
        # czytaj-env.sh hashes realpath of the LITERAL dir; match that exactly.
        py = hashlib.sha1(os.path.realpath(d).encode("utf-8")).hexdigest()
        check(f"shell==python key [{d}]", shell == py, f"shell={shell} py={py}")
    rd = subprocess.run(["bash", "-c", f'source "{env_sh}"; printf %s "$CZYTAJ_RUN_DIR"'],
                        capture_output=True, text=True).stdout.strip()
    fd = subprocess.run(["bash", "-c", f'source "{env_sh}"; printf %s "$CZYTAJ_FLAG_DIR"'],
                        capture_output=True, text=True).stdout.strip()
    check("shell==python RUN_DIR", rd == cz.RUN_DIR, f"shell={rd} py={cz.RUN_DIR}")
    check("shell==python FLAG_DIR", fd == cz.FLAG_DIR, f"shell={fd} py={cz.FLAG_DIR}")
    sk = subprocess.run(["bash", "-c", f'source "{env_sh}"; printf %s "$CZYTAJ_SHIZUKU_FLAG"'],
                        capture_output=True, text=True).stdout.strip()
    check("shell==python SHIZUKU_FLAG", sk == cz.SHIZUKU_FLAG, f"shell={sk} py={cz.SHIZUKU_FLAG}")
    # M7: pin the other cross-language SSOT values too (written by bash AND read/written by
    # python, consumed cross-process) so a one-sided rename of any of them drifts RED here.
    for var, pyval, label in (("CZYTAJ_LOG", cz.LOG_FILE, "LOG_FILE"),
                              ("CZYTAJ_PAUSE_FLAG", cz.PAUSE_FLAG, "PAUSE_FLAG"),
                              ("CZYTAJ_KEYPAUSE_STATE", cz.KEYPAUSE_STATE, "KEYPAUSE_STATE")):
        sv = subprocess.run(["bash", "-c", f'source "{env_sh}"; printf %s "${var}"'],
                            capture_output=True, text=True).stdout.strip()
        check(f"shell==python {label}", sv == pyval, f"shell={sv} py={pyval}")
    # M13: pin the in-turn audio-client kill set (shell array == python tuple), so adding/removing
    # an audio client can't silently diverge the two languages (the shotgun-surgery the audit flagged).
    acp = subprocess.run(
        ["bash", "-c", f'source "{env_sh}"; printf "%s\\n" "${{CZYTAJ_AUDIO_CLIENT_PATS[@]}}"'],
        capture_output=True, text=True).stdout.strip().splitlines()
    check("shell==python AUDIO_CLIENT_PATS", acp == list(cz.AUDIO_CLIENT_PATS),
          f"shell={acp} py={list(cz.AUDIO_CLIENT_PATS)}")
    # ENV-RESOLUTION parity (S3's ACTUAL divergence vector, not just the sha1 algorithm):
    # exercise the full caller path — shell ${CLAUDE_PROJECT_DIR:-$PWD}+czytaj_project_key vs
    # python project_key() (project_dir() = CLAUDE_PROJECT_DIR or cwd or getcwd()) — under
    # unset / empty-string / set, so a future regression in EITHER resolution goes RED here.
    tcwd = "/root/projekty/KFG-Addons" if os.path.isdir("/root/projekty/KFG-Addons") else home
    tother = "/root" if tcwd != "/root" else "/tmp"   # a dir != cwd, so 'set' truly exercises resolution
    base = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    base["PWD"] = tcwd
    base["PYTHONPATH"] = HOOK_DIR + os.pathsep + base.get("PYTHONPATH", "")  # import czytaj_paths from a foreign cwd
    for label, cpd in (("unset", None), ("empty", ""), ("set-distinct", tother)):
        e = dict(base) if cpd is None else {**base, "CLAUDE_PROJECT_DIR": cpd}
        shk = subprocess.run(
            ["bash", "-c", f'source "{env_sh}"; czytaj_project_key "${{CLAUDE_PROJECT_DIR:-$PWD}}"'],
            capture_output=True, text=True, env=e, cwd=tcwd).stdout.strip()
        pyk = subprocess.run(
            [sys.executable or "python3", "-c", "import czytaj_paths as c; print(c.project_key(''))"],
            capture_output=True, text=True, env=e, cwd=tcwd).stdout.strip()
        check(f"env-resolution key parity [CLAUDE_PROJECT_DIR {label}]",
              shk == pyk and len(shk) == 40, f"shell={shk} py={pyk}")
else:
    check("czytaj-env.sh present", False, env_sh)

# 4. gate hooks run with an OFF stdin and exit 0 -----------------------------
fake = json.dumps({"cwd": "/tmp/__czytaj_selftest_no_such_project__", "transcript_path": ""})
for hook in ("stop.py", "pre-tool-use.py"):
    p = os.path.join(HOOK_DIR, hook)
    if os.path.isfile(p):
        r = subprocess.run([sys.executable or "python3", p], input=fake,
                           capture_output=True, text=True, timeout=30)
        check(f"{hook} OFF-stdin exit 0", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr.strip()[:120]}")

# 5. bash -n on every shell script -------------------------------------------
for sh in ("czytaj-env.sh", "toggle.sh", "user-prompt-submit.sh", "stop.sh", "pre-tool-use.sh"):
    p = os.path.join(HOOK_DIR, sh)
    if os.path.isfile(p):
        r = subprocess.run(["bash", "-n", p], capture_output=True, text=True)
        check(f"bash -n {sh}", r.returncode == 0, r.stderr.strip()[:120])

# 6. volume-key gate (2026-10-05) ---------------------------------------------
# Regression: with Shizuku gone, rish times out (~7s) → the foreground probe failed CLOSED and
# EVERY accessibility key press was dropped as "locked/other-app". A DEAD probe must now trust the
# a11y flag (the service gates Termux-foreground + unlocked itself); a WORKING probe still gates.
vw = volume_watcher
import tempfile
# Playback tests run _play_chunked: never let them mark the LIVE chunk-gap stamp, or a selftest during
# a real read would light the keyboard's dot (2026-11-25).
cz.AUDIO_GAP_STAMP = os.path.join(tempfile.mkdtemp(prefix="czytaj-selftest-gap-"), "gap.ts")
_orig = (vw._run_shell, vw._czytaj_audio_playing, vw._read_back, vw._toggle_pause, vw.FLAG_DIR)
vw.FLAG_DIR = tempfile.mkdtemp(prefix="czytaj-selftest-flags-")
open(os.path.join(vw.FLAG_DIR, ".keepwarm-readback"), "w").close()   # dotfile ≠ reading on
fired = []
vw._czytaj_audio_playing = lambda: False
vw._read_back = lambda: fired.append("up")
vw._toggle_pause = lambda: fired.append("down")
try:
    # 2026-10-10 (Kamil): read-back ON DEMAND works with /czytaj OFF everywhere too — /czytaj only
    # switches AUTO-reading; a volume key in Termux always reads (supersedes the 2026-10-06 OFF gate).
    fired.clear()
    vw._fg_cache.update({"t": 0.0, "v": False, "dead_t": None})
    vw._run_shell = lambda *a, **k: (False, "")
    vw._gated_action(vw.KEY_VOLUMEUP)
    check("volume gate: /czytaj OFF everywhere → still reads on demand", fired == ["up"], f"fired={fired}")
    open(os.path.join(vw.FLAG_DIR, "selftestproject.flag"), "w").close()   # /czytaj ON in one project
    for label, probe, want in (
        ("dead probe (Shizuku gone) → act", (False, ""), ["up"]),
        ("probe says other app → skip", (True, "mCurrentFocus=Window{1 u0 com.android.systemui}"), []),
        ("probe says Termux → act", (True, "mCurrentFocus=Window{1 u0 com.termux/.app.TermuxActivity}"), ["up"]),
    ):
        fired.clear()
        vw._fg_cache.update({"t": 0.0, "v": False, "dead_t": None})
        vw._run_shell = lambda *a, _p=probe, **k: _p
        vw._gated_action(vw.KEY_VOLUMEUP)
        check(f"volume gate: {label}", fired == want, f"fired={fired}")
finally:
    import shutil
    shutil.rmtree(vw.FLAG_DIR, ignore_errors=True)   # our own mkdtemp dir
    vw._run_shell, vw._czytaj_audio_playing, vw._read_back, vw._toggle_pause, vw.FLAG_DIR = _orig

# 7. /czytaj toggles WITHOUT a model turn (2026-10-06) ------------------------
# The UserPromptSubmit hook intercepts the /czytaj prompt, runs toggle.sh and BLOCKS the prompt
# (decision:block) so Claude never answers. A message merely mentioning /czytaj must pass through.
import tempfile as _tf


def _sandbox_home(prefix):
    """Isolated HOME (hooks symlinked) + PATH shims, so the toggle/UPS hooks under test touch
    NOTHING live (2026-10-10: the selftest's global `pkill` of piper_stream/paplay/media-player
    cut the user's read-back mid-play, and a real-HOME ON/OFF reset the active-session marker)."""
    h = _tf.mkdtemp(prefix=prefix)
    os.makedirs(os.path.join(h, ".claude", "czytaj-flags"))
    os.symlink(os.path.dirname(HOOK_DIR), os.path.join(h, ".claude", "hooks"))
    b = os.path.join(h, "bin")
    os.makedirs(b)
    for name, body in (("pkill", 'echo "$*" >> "$HOME/pkill.log"; exit 1'), ("nohup", "exit 0"),
                       ("termux-media-player", "exit 0")):
        with open(os.path.join(b, name), "w") as f:
            f.write(f"#!/bin/sh\n{body}\n")
        os.chmod(os.path.join(b, name), 0o755)
    return h, b


_proj = _tf.mkdtemp(prefix="czytaj-selftest-proj-")
_home7, _bin7 = _sandbox_home("czytaj-selftest-home7-")
# key from the temp dir itself (NOT cz.project_key(): that prefers $CLAUDE_PROJECT_DIR, i.e. the
# REAL session project — the first draft of this test toggled the user's own flag).
_flag = os.path.join(_home7, ".claude", "czytaj-flags",
                     hashlib.sha1(os.path.realpath(_proj).encode()).hexdigest() + ".flag")
_ups = os.path.join(HOOK_DIR, "user-prompt-submit.sh")


def _ups_run(prompt):
    env = {**os.environ, "CLAUDE_PROJECT_DIR": _proj, "HOME": _home7,
           "PATH": _bin7 + os.pathsep + os.environ["PATH"]}
    return subprocess.run(["bash", _ups], input=json.dumps({"prompt": prompt, "transcript_path": ""}),
                          capture_output=True, text=True, timeout=30, env=env, cwd=_proj).stdout


try:
    out = _ups_run("/czytaj")
    check("/czytaj ON: blocked + flag set", '"decision": "block"' in out.replace('":"', '": "')
          and os.path.isfile(_flag), out.strip()[:120])
    try:   # reading ON + an ordinary prompt → the context JSON Claude Code must be able to parse
        _ctx = json.loads(_ups_run("zwykla wiadomosc"))["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError) as e:
        _ctx = f"<invalid: {e!r}>"
    check("UPS context JSON valid when reading ON", _ctx.startswith("TRYB CZYTANIA"), _ctx[:80])
    # 2026-10-10: ONE pkill per audio-client sweep — each pkill scans /proc (~1.1s on PRoot), and
    # the old per-pattern loop cost ~4.5s on every prompt while reading ON (and ~10s for /czytaj OFF).
    _pk = os.path.join(_home7, "pkill.log")
    _calls7 = open(_pk).read().splitlines() if os.path.isfile(_pk) else []
    check("UPS (reading ON): one pkill sweeps every audio client",
          len(_calls7) == 1 and all(pt in _calls7[0] for pt in cz.AUDIO_CLIENT_PATS), str(_calls7))
    out = _ups_run("<command-message>czytaj</command-message>\n<command-name>/czytaj</command-name>")
    check("/czytaj OFF (expanded form): blocked + flag cleared", '"decision": "block"' in out.replace('":"', '": "')
          and not os.path.isfile(_flag), out.strip()[:120])
    out = _ups_run("czy /czytaj da sie zrobic bez modelu?")
    check("prose mentioning /czytaj passes through", "block" not in out and not os.path.isfile(_flag),
          out.strip()[:120])
finally:
    if os.path.isfile(_flag):
        os.remove(_flag)   # our own temp project's flag
    os.rmdir(_proj)
    import shutil as _sh7
    _sh7.rmtree(_home7, ignore_errors=True)   # our own mkdtemp sandbox

# 8. /czytaj OFF of the LAST reading project stays under the hook timeout (2026-10-06) ----------
# Live bug: toggle.sh's teardown ran `termux-media-player stop` in the FOREGROUND; Termux:API took
# >10s, Claude Code killed the hook, the block never arrived and the prompt reached the model.
# Isolated HOME (hooks symlinked) so FLAG_DIR holds ONLY our flag → the teardown path runs;
# a PATH shim makes termux-media-player hang like the real one.
import time as _t
_home, _bin = _sandbox_home("czytaj-selftest-home-")   # + pkill/nohup shims: no live process is hit
with open(os.path.join(_bin, "termux-media-player"), "w") as f:   # overrides the no-op shim: hangs
    f.write("#!/bin/sh\nsleep 20\n")
os.chmod(os.path.join(_bin, "termux-media-player"), 0o755)
_p2 = _tf.mkdtemp(prefix="czytaj-selftest-proj2-")
open(os.path.join(_home, ".claude", "czytaj-flags",
                  hashlib.sha1(os.path.realpath(_p2).encode()).hexdigest() + ".flag"), "w").close()
_env = {**os.environ, "HOME": _home, "CLAUDE_PROJECT_DIR": _p2, "PATH": _bin + os.pathsep + os.environ["PATH"]}
_t0 = _t.monotonic()
try:
    _out = subprocess.run(["bash", _ups], input=json.dumps({"prompt": "/czytaj", "transcript_path": ""}),
                          capture_output=True, text=True, timeout=30, env=_env, cwd=_p2).stdout
except subprocess.TimeoutExpired:
    _out = ""
_dt = _t.monotonic() - _t0
check("/czytaj OFF (last project) answers < 8s with a block", _dt < 8 and '"decision":"block"' in _out,
      f"{_dt:.1f}s out={_out.strip()[:80]}")
_pk8 = os.path.join(_home, "pkill.log")
_calls8 = open(_pk8).read().splitlines() if os.path.isfile(_pk8) else []
check("/czytaj OFF teardown: one pkill sweeps every audio client",
      len(_calls8) == 1 and all(pt in _calls8[0] for pt in cz.AUDIO_CLIENT_PATS), str(_calls8))
_sp_run = _speak.subprocess.run
_calls_py = []
_speak.subprocess.run = lambda argv, *a, **k: (_calls_py.append(argv)
                                               or subprocess.CompletedProcess(argv, 1, stdout="", stderr=""))
try:
    _speak._kill_audio_chain()   # runs before EVERY Vol+ read-back
finally:
    _speak.subprocess.run = _sp_run
_pk_py = [c for c in _calls_py if c and c[0] == "pkill"]
check("Vol+ audio stop: one pkill sweeps every audio client",
      len(_pk_py) == 1 and all(pt in _pk_py[0][-1] for pt in cz.AUDIO_CLIENT_PATS), str(_pk_py))
subprocess.run(["pkill", "-f", _bin], capture_output=True)   # reap our own sleeping shim
import shutil as _sh
_sh.rmtree(_home, ignore_errors=True)
os.rmdir(_p2)

# 9. In-app playback bridge: watcher's /press decision (2026-10-06) ---------------------------
# The Voice Keyboard asks the watcher (127.0.0.1) what to play and plays the cached wav ITSELF —
# skipping the ~2.4s-per-call termux-media-player bridge. _press(key, fg, app_playing) → (status, body).
_o9 = (vw.FLAG_DIR, vw.readback_cached_wav, vw.read_message_back, vw._toggle_pause,
       vw._czytaj_audio_playing, vw._stop_termux_audio)
_fd9 = _tf.mkdtemp(prefix="czytaj-selftest-flags9-")
_wav9 = os.path.join(_fd9, "x.wav")
with open(_wav9, "wb") as f:
    f.write(b"RIFF-test-wav")
_calls9 = []
vw.FLAG_DIR = _fd9
vw.readback_cached_wav = lambda n: (_calls9.append(("wav", n)) or _wav9)
vw.read_message_back = lambda n: _calls9.append(("synth", n))
vw._toggle_pause = lambda: _calls9.append(("pause",))
vw._czytaj_audio_playing = lambda: False
vw._stop_termux_audio = lambda: _calls9.append(("stop-termux",))
try:
    vw._last_read_ts = -1e9
    st, body = vw._press("up", "termux", False)
    check("bridge: /czytaj OFF → Vol+ in Termux still 200 + wav", st == 200 and body == b"RIFF-test-wav",
          f"{st} {_calls9}")
    _calls9.clear()
    vw._last_read_ts = -1e9
    open(os.path.join(_fd9, "proj.flag"), "w").close()
    st, body = vw._press("up", "termux", False)
    check("bridge: Vol+ in Termux → 200 + wav of n=1", st == 200 and body == b"RIFF-test-wav"
          and ("wav", 1) in _calls9 and ("stop-termux",) in _calls9, f"{st} {_calls9}")
    _calls9.clear()
    st, body = vw._press("up", "termux", True)
    check("bridge: Vol+ while app plays → scrub n=2", st == 200 and ("wav", 2) in _calls9, f"{st} {_calls9}")
    # 2026-10-24 (Kamil): scrubbed one message too far back → double Vol− = one message FORWARD
    # (the keyboard sends key=fwd); never past the newest.
    _calls9.clear()
    st, body = vw._press("up", "termux", True)                 # n=3
    _calls9.clear()
    st, body = vw._press("fwd", "termux", True)
    check("bridge: fwd steps one message forward (3 → 2)", st == 200 and ("wav", 2) in _calls9, f"{st} {_calls9}")
    _calls9.clear()
    vw._press("fwd", "termux", True)
    _calls9.clear()
    st, body = vw._press("fwd", "termux", True)
    check("bridge: fwd stops at the newest message (n=1)", st == 200 and ("wav", 1) in _calls9, f"{st} {_calls9}")
    # 2026-11-25 (Kamil): Vol+ pressed before the new reply was in the transcript read the previous
    # one; Vol+ again went further back, and pause (Vol−, the keyboard's own player) + Vol+ still
    # scrubbed back (a paused player counts as playing). Vol+ on a paused read = from the newest.
    vw._press("up", "termux", True); vw._press("up", "termux", True)   # scrubbed back to n=3+
    _calls9.clear()
    try:
        st, body = vw._press("up", "termux", True, paused=True)
    except TypeError as _e9:
        st = repr(_e9)[:60]
    check("bridge: Vol+ on a paused read starts again from the newest (n=1)",
          st == 200 and ("wav", 1) in _calls9, f"{st} {_calls9}")
    _calls9.clear()
    st, body = vw._press("up", "termux", True)
    check("bridge: ...and the next Vol+ goes back from there (n=2)",
          st == 200 and ("wav", 2) in _calls9, f"{st} {_calls9}")
    _calls9.clear()
    _calls9.clear()
    vw.readback_cached_wav = lambda n: (_calls9.append(("wav", n)) or "")
    vw._last_read_ts = -1e9
    st, body = vw._press("up", "termux", False)
    for _ in range(40):   # the MISS synth is started on a THREAD — wait for it, or it lands in the next check
        if ("synth", 1) in _calls9:
            break
        _t.sleep(0.05)
    check("bridge: cache MISS → 202 + Termux-side synth", st == 202 and ("synth", 1) in _calls9, f"{st} {_calls9}")
    _calls9.clear()
    st, body = vw._press("up", "locked", False)
    check("bridge: locked + nothing playing → 204", st == 204 and not _calls9, f"{st} {_calls9}")
    vw._czytaj_audio_playing = lambda: True
    st, body = vw._press("down", "locked", False)
    check("bridge: Vol- locked while Termux reads → pause", st == 204 and ("pause",) in _calls9, f"{st} {_calls9}")
finally:
    (vw.FLAG_DIR, vw.readback_cached_wav, vw.read_message_back, vw._toggle_pause,
     vw._czytaj_audio_playing, vw._stop_termux_audio) = _o9
    _sh.rmtree(_fd9, ignore_errors=True)

# 10. Reading settings from the keyboard's "Czytanie" tab (2026-10-06) ----------------------------
# voice / speed / keys on-off / swap / scrub window live in czytaj-settings.json; the keyboard
# reads+writes them through the bridge (/status, /set, /toggle).
_sf = os.path.join(_tf.mkdtemp(prefix="czytaj-selftest-settings-"), "s.json")
d = cz.load_settings(_sf)
check("settings: defaults = today's behaviour", d["voice"] == "pl_PL-gosia-medium"
      and abs(float(cz.length_scale_for(d["speed"])) - 0.6) < 1e-6 and d["keys"] and not d["swap"], str(d))
d = cz.save_settings({"voice": "pl_PL-darkman-medium", "speed": 2.0, "swap": True}, _sf)
check("settings: save merges + persists", cz.load_settings(_sf) == d and d["voice"] == "pl_PL-darkman-medium"
      and d["keys"] and cz.length_scale_for(d["speed"]) == "0.500", str(d))
d = cz.save_settings({"voice": "../../etc/passwd", "speed": 99, "scrub_s": -3}, _sf)
check("settings: bad values rejected/clamped", d["voice"] == "pl_PL-darkman-medium" and d["speed"] <= 3.0
      and d["scrub_s"] >= 1, str(d))
_o10 = (vw.load_settings, vw.FLAG_DIR)
_fd10 = _tf.mkdtemp(prefix="czytaj-selftest-flags10-")
open(os.path.join(_fd10, "p.flag"), "w").close()
vw.FLAG_DIR = _fd10
try:
    vw.load_settings = lambda: {**cz.SETTINGS_DEFAULTS, "keys": False}
    st, _ = vw._press("up", "termux", False)
    check("settings: keys OFF → bridge 204", st == 204, str(st))
finally:
    vw.load_settings, vw.FLAG_DIR = _o10
    _sh.rmtree(_fd10, ignore_errors=True)
_sp = _speak.__dict__
k1 = _speak._readback_key("tekst", {**cz.SETTINGS_DEFAULTS})
k2 = _speak._readback_key("tekst", {**cz.SETTINGS_DEFAULTS, "voice": "pl_PL-darkman-medium"})
check("settings: read-back cache keyed by voice", k1 != k2, f"{k1[:8]} {k2[:8]}")
_sh.rmtree(os.path.dirname(_sf), ignore_errors=True)

# 10b. Wilga — second engine picked by the voice name (2026-12-05) ------------------------------------
check("wilga: voice names", cz.is_wilga("pl_PL-wilga_marta") and not cz.is_wilga("pl_PL-wilga_nobody")
      and not cz.is_wilga("pl_PL-darkman-medium"))
_sf = os.path.join(_tf.mkdtemp(prefix="czytaj-selftest-wilga-"), "s.json")
d = cz.save_settings({"voice": "pl_PL-wilga_nela"}, _sf)
check("wilga: settings accept a Wilga voice", d["voice"] == "pl_PL-wilga_nela", str(d))
_sh.rmtree(os.path.dirname(_sf), ignore_errors=True)
_ow = (cz.WILGA_PYTHON, cz.WILGA_MODEL_DIR)
cz.WILGA_PYTHON = "/nonexistent/python"
try:
    check("wilga: not installed → not offered", not any(cz.is_wilga(v) for v in cz.available_voices()))
finally:
    cz.WILGA_PYTHON, cz.WILGA_MODEL_DIR = _ow
_c = cz.wilga_cmd("pl_PL-wilga_kuba", once="/tmp/x.raw")
check("wilga: cmd = voice + tempo (1/length_scale) + one-shot path",
      _c[2:4] == ["--voice", "kuba"] and abs(float(_c[5]) - 1 / float(cz.PIPER_LENGTH_SCALE)) < 1e-3
      and _c[-2:] == ["--once", "/tmp/x.raw"], str(_c))
if cz.wilga_installed():
    check("wilga: installed → all 7 voices offered after piper's",
          [v for v in cz.available_voices() if cz.is_wilga(v)] == [cz.WILGA_PREFIX + n for n in cz.WILGA_VOICE_NAMES])
    _wd = _tf.mkdtemp(prefix="czytaj-selftest-wilgad-")
    _d = subprocess.Popen(cz.wilga_cmd("pl_PL-wilga_marta"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
    try:
        _ready = _d.stdout.readline().strip()
        _res = []
        for _i, _tx in enumerate(("Mamy 5 kotów.", "— —")):   # 2nd: nothing to pronounce → silence, not ERR
            _p = os.path.join(_wd, f"{_i}.raw")
            _d.stdin.write(f"{_p}\n{_tx}\n".encode()); _d.stdin.flush()
            _res.append((_d.stdout.readline().strip(), os.path.getsize(_p) if os.path.exists(_p) else 0))
        _d.stdin.close()
        check("wilga: daemon READY, raw float32 per request, symbols-only → OK + silence",
              _ready == b"READY" and _res[0][0] == b"OK" and _res[0][1] > 24000 * 4 * 0.3
              and _res[1] == (b"OK", int(24000 * 0.1) * 4) and _d.wait(10) == 0, f"{_ready} {_res}")
    finally:
        if _d.poll() is None:
            _d.kill()
        _sh.rmtree(_wd, ignore_errors=True)

# 10c. /sample — a voice preview for the Czytanie tab's ▶ (2026-12-05) --------------------------------
_osd = vw.SAMPLE_DIR
vw.SAMPLE_DIR = _tf.mkdtemp(prefix="czytaj-selftest-sample-")
try:
    st, body = vw._sample({"voice": "pl_PL-nobody-medium"})
    check("sample: unknown voice → 404, nothing synthesized", st == 404 and not body and not os.listdir(vw.SAMPLE_DIR))
    if cz.wilga_installed():
        import io as _io10, wave as _wave10
        st, body = vw._sample({"voice": "pl_PL-wilga_nela"})
        _w = _wave10.open(_io10.BytesIO(body)) if st == 200 else None
        check("sample: Wilga voice → 200 wav at 24 kHz, a few seconds",
              _w is not None and _w.getframerate() == 24000 and _w.getnframes() > 24000 * 2, str(st))
        _t0 = _t.monotonic()
        st2, body2 = vw._sample({"voice": "pl_PL-wilga_nela"})
        check("sample: second tap = cached, same bytes", st2 == 200 and body2 == body and _t.monotonic() - _t0 < 0.5)
finally:
    _sh.rmtree(vw.SAMPLE_DIR, ignore_errors=True)
    vw.SAMPLE_DIR = _osd

# 11. /czytaj ON = AUTO-read in that window; OFF = silent until a volume key (Kamil 2026-10-10) ----
# Supersedes 2026-10-07 "on demand only". The Stop + PreToolUse hooks speak by themselves only where
# /czytaj is ON (is_active(cwd)); the Stop hook pre-renders for Vol+ regardless of mode.
import importlib.util as _iu
import io as _io


def _load_hook(name):
    spec = _iu.spec_from_file_location(name.replace("-", "_"), os.path.join(HOOK_DIR, name))
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run_hooks(active):
    said, pre = [], []
    for hook in ("stop.py", "pre-tool-use.py"):
        m = _load_hook(hook)
        m.is_active = lambda *a, **k: active
        m.is_recording = lambda: False
        m.is_in_call = lambda: False
        m.speak_new_text = lambda *a, _h=hook, **k: said.append(_h) or 0
        if hasattr(m, "_precache_latest"):
            m._precache_latest = lambda t: pre.append(t)
        _stdin = sys.stdin
        sys.stdin = _io.StringIO(json.dumps({"cwd": "/root/projekty/X", "transcript_path": "/tmp/t.jsonl"}))
        try:
            m.main()
        finally:
            sys.stdin = _stdin
    return said, pre


_said, _pre = _run_hooks(True)
check("auto-read: reading ON → Stop + PreToolUse speak", sorted(_said) == ["pre-tool-use.py", "stop.py"],
      f"spoke from {_said}")
check("auto-read: Stop hook pre-renders for Vol+ (reading ON)", _pre == ["/tmp/t.jsonl"], str(_pre))
_said, _pre = _run_hooks(False)
check("auto-read: reading OFF → no hook speaks by itself", _said == [], f"spoke from {_said}")
check("auto-read: Stop hook pre-renders for Vol+ (reading OFF)", _pre == ["/tmp/t.jsonl"], str(_pre))

# 12. Vol+ reads the tmux window ON SCREEN, not another session's (Kamil 2026-10-10) -------------
# Regression: a DETACHED background session (auto-wznow) has its own active window, so the
# "11" (pane_active+window_active) match hit it first → Termux home → wrong window read back.
# Also: a stale tmux-0 socket (plain `tmux` run from PRoot, no server) was picked as the newest
# socket → empty answer → fallback to an old session marker → another window read back.
import re as _re

_panes12 = [  # as list-panes -a prints them: sessions alphabetical, auto-wznow before main
    {"session_name": "auto-wznow", "session_attached": "0", "session_activity": "1790912580",
     "pane_active": "1", "window_active": "1", "pane_current_path": _speak.TERMUX_HOME},
    {"session_name": "main", "session_attached": "1", "session_activity": "1791620491",
     "pane_active": "1", "window_active": "0", "pane_current_path": _speak.TERMUX_HOME + "/projekty/UtilityHub"},
    {"session_name": "main", "session_attached": "1", "session_activity": "1791620491",
     "pane_active": "1", "window_active": "1", "pane_current_path": _speak.TERMUX_HOME + "/projekty/StairsForYou"},
]


def _fake_tmux12(argv, **k):
    if "/tmux-0/" in argv[argv.index("-S") + 1]:   # stale PRoot-uid socket: no server behind it
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no server running")
    fmt = argv[argv.index("-F") + 1]
    out = "\n".join(_re.sub(r"#\{(\w+)\}", lambda m, _p=p: _p.get(m.group(1), ""), fmt) for p in _panes12)
    return subprocess.CompletedProcess(argv, 0, stdout=out + "\n", stderr="")


_o12 = (_speak.subprocess.run, _speak._transcript_for_project)
_speak.subprocess.run = _fake_tmux12
_speak._transcript_for_project = lambda p: p
_real_isfile = os.path.isfile
_speak.os.path.isfile = lambda p: p.endswith("/bin/tmux") or _real_isfile(p)
import glob as _glob12
_real_glob = _glob12.glob
_glob12.glob = lambda pat, *a, **k: ["/fake/tmux-0/default", "/fake/tmux-10387/default"] if "tmux-" in pat else _real_glob(pat, *a, **k)
try:
    _got12 = _speak._tmux_active_transcript_raw()
finally:
    _speak.subprocess.run, _speak._transcript_for_project = _o12[0], _o12[1]
    _speak.os.path.isfile = _real_isfile
    _glob12.glob = _real_glob
check("Vol+ window: live tmux socket + on-screen session win (dead socket, detached session)",
      _got12 == "/root/projekty/StairsForYou", f"got={_got12!r}")

# 13. A superseded synth server exits at once, not after 30 min idle (2026-10-10) ---------------
# Live: 5 server generations piled up (one per missed ping), each pinning a ~86MB piper-daemon and
# CPU, and the cold one-shot fallback timed out at 60s. A new generation must retire the old one.
# Real daemon, isolated short HOME (AF_UNIX path limit is 108 chars).
import signal as _sig
_h13 = _tf.mkdtemp(prefix="czh13-", dir="/tmp")
os.makedirs(os.path.join(_h13, ".claude", "czytaj-flags"))
open(os.path.join(_h13, ".claude", "czytaj-flags", "x.flag"), "w").close()
_env13 = {**os.environ, "HOME": _h13}
_pidf13 = os.path.join(_h13, ".cache", "czytaj", "piper-server", "server.pid")
_srv = os.path.join(HOOK_DIR, "piper_server.py")


def _pid13():
    try:
        return int(open(_pidf13).read().strip())
    except (OSError, ValueError):
        return 0


def _alive13(p):
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False


_a13 = _b13 = 0
try:
    # Generation A spawned by a CLIENT (as precache/piper_stream do). It must run as its own
    # piper_server.py process: a fork() inherited the client's argv, so the audio-client
    # `pkill -f 'python.*piper_stream\.py'` (UPS hook every turn, /czytaj OFF) killed the server too.
    subprocess.run([sys.executable or "python3", "-c",
                    "import sys; sys.path.insert(0, %r); import piper_server; piper_server.ensure_running()" % HOOK_DIR],
                   env=_env13, timeout=60)
    _a13 = _pid13()
    try:
        _cmd13 = open(f"/proc/{_a13}/cmdline", "rb").read().replace(b"\0", b" ").decode()
    except OSError:
        _cmd13 = ""
    check("synth server: runs as piper_server.py, not under the spawning client's argv",
          "piper_server.py" in _cmd13 and "-c" not in _cmd13.split(), f"pid={_a13} cmd={_cmd13[:90]!r}")
    _sock13 = subprocess.run([sys.executable or "python3", "-c",
                              "import sys; sys.path.insert(0, %r); import czytaj_paths as cz; print(cz.SOCKET_PATH)" % HOOK_DIR],
                             env=_env13, capture_output=True, text=True, timeout=30).stdout.strip()
    os.unlink(_sock13)   # = a missed ping
    subprocess.run([sys.executable or "python3", _srv, "start"], env=_env13, timeout=60)
    _b13 = _pid13()
    _t13 = _t.monotonic()
    while _a13 and _alive13(_a13) and _t.monotonic() - _t13 < 8:
        _t.sleep(0.2)
    check("synth server: a superseded generation exits (no orphan daemon)",
          _a13 > 0 and _b13 > 0 and _a13 != _b13 and not _alive13(_a13),
          f"old={_a13} alive={_alive13(_a13) if _a13 else '-'} new={_b13}")
finally:
    for _p in (_a13, _b13):
        if _p and _alive13(_p):
            os.kill(_p, _sig.SIGTERM)
    _t.sleep(2.5)   # let shutdown() stop each piper-daemon before the dir goes
    _sh.rmtree(_h13, ignore_errors=True)

# 14. A slow-to-answer server is waited for, not cut off (2026-10-10) ---------------------------
# Live: a fresh generation is bound + PID-written but on PRoot needs a moment to reach accept();
# the waiting client's 0.3s ping missed it and server_alive() UNLINKED the live server's socket —
# unreachable for good, the next client spawned another generation (588 "no pong" in one morning).
_h14 = _tf.mkdtemp(prefix="czh14-", dir="/tmp")
os.makedirs(os.path.join(_h14, ".claude", "czytaj-flags"))
_r14 = subprocess.run([sys.executable or "python3", "-c", r'''
import json, os, socket, sys, threading, time
sys.path.insert(0, %r)
import piper_server as ps
ps.RUN_DIR.mkdir(parents=True, exist_ok=True)
ps.SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
s = socket.socket(socket.AF_UNIX); s.bind(str(ps.SOCKET_PATH)); s.listen(4)
ps.PID_FILE.write_text(str(os.getpid()))
def late_accept():
    time.sleep(0.8)                       # bound + PID written, accept() not reached yet
    while True:
        c, _ = s.accept(); c.recv(256); c.sendall(b'{"ok":true}\n'); c.close()
threading.Thread(target=late_accept, daemon=True).start()
ok = False
t0 = time.monotonic()
while time.monotonic() - t0 < 4 and not ok:
    ok = ps.server_alive()
    time.sleep(0.1)
print(json.dumps({"alive": ok, "sock": ps.SOCKET_PATH.exists()}))
''' % HOOK_DIR], env={**os.environ, "HOME": _h14}, capture_output=True, text=True, timeout=30)
try:
    _o14 = json.loads(_r14.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    _o14 = {"err": (_r14.stderr or _r14.stdout)[-200:]}
check("synth server: a slow first pong is waited for, socket kept",
      _o14.get("alive") is True and _o14.get("sock") is True, str(_o14))
_sh.rmtree(_h14, ignore_errors=True)
# A BUSY server (connection accepted, pong late — PRoot under a cold one-shot synth's load) is
# alive, not dead: calling it dead spawned a rival that SIGTERMed it mid-synth (churn, 12:52-12:56).
_h14b = _tf.mkdtemp(prefix="czh14b-", dir="/tmp")
os.makedirs(os.path.join(_h14b, ".claude", "czytaj-flags"))
_r14b = subprocess.run([sys.executable or "python3", "-c", r'''
import json, os, socket, sys, threading, time
sys.path.insert(0, %r)
import piper_server as ps
ps.RUN_DIR.mkdir(parents=True, exist_ok=True)
ps.SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
s = socket.socket(socket.AF_UNIX); s.bind(str(ps.SOCKET_PATH)); s.listen(4)
ps.PID_FILE.write_text(str(os.getpid()))
def slow():
    while True:
        c, _ = s.accept(); c.recv(256); time.sleep(3); c.sendall(b'{"ok":true}\n'); c.close()
threading.Thread(target=slow, daemon=True).start()
print(json.dumps({"alive": ps.server_alive(), "sock": ps.SOCKET_PATH.exists()}))
''' % HOOK_DIR], env={**os.environ, "HOME": _h14b}, capture_output=True, text=True, timeout=30)
try:
    _o14b = json.loads(_r14b.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    _o14b = {"err": (_r14b.stderr or _r14b.stdout)[-200:]}
check("synth server: busy (late pong) counts as alive, not dead",
      _o14b.get("alive") is True and _o14b.get("sock") is True, str(_o14b))
_sh.rmtree(_h14b, ignore_errors=True)
# A server whose listen backlog is FULL (several clients at once while it is slow) refuses new
# connects instantly with EAGAIN — that is overload, not death (live 2026-10-10 17:30: 405
# "unreachable" while the server was alive → rivals spawned, synths fell to the cold one-shot).
_h14c = _tf.mkdtemp(prefix="czh14c-", dir="/tmp")
os.makedirs(os.path.join(_h14c, ".claude", "czytaj-flags"))
_r14c = subprocess.run([sys.executable or "python3", "-c", r'''
import json, os, socket, sys
sys.path.insert(0, %r)
import piper_server as ps
ps.RUN_DIR.mkdir(parents=True, exist_ok=True)
ps.SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
s = socket.socket(socket.AF_UNIX); s.bind(str(ps.SOCKET_PATH)); s.listen(1)   # never accepts
ps.PID_FILE.write_text(str(os.getpid()))
held = []
for _ in range(8):                      # fill the backlog
    c = socket.socket(socket.AF_UNIX); c.setblocking(False)
    try:
        c.connect(str(ps.SOCKET_PATH)); held.append(c)
    except OSError:
        break
print(json.dumps({"alive": ps.server_alive(), "sock": ps.SOCKET_PATH.exists()}))
''' % HOOK_DIR], env={**os.environ, "HOME": _h14c}, capture_output=True, text=True, timeout=30)
try:
    _o14c = json.loads(_r14c.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    _o14c = {"err": (_r14c.stderr or _r14c.stdout)[-200:]}
check("synth server: full listen backlog (EAGAIN) counts as busy, not dead",
      _o14c.get("alive") is True and _o14c.get("sock") is True, str(_o14c))
_sh.rmtree(_h14c, ignore_errors=True)
_ps_src = open(os.path.join(HOOK_DIR, "piper_server.py")).read()
check("synth server: listen backlog sized for many concurrent clients (>=32)",
      any(int(m) >= 32 for m in __import__("re").findall(r"sock\.listen\((\d+)\)", _ps_src)),
      str(__import__("re").findall(r"sock\.listen\((\d+)\)", _ps_src)))

# 15. Long messages are read WHOLE, in chunks (Kamil 2026-10-12) -------------------------------
# A long reply was cut: speech capped at 2000 chars, and one synth call for the whole text both
# delays the first word and hits the daemon's 40s read timeout. Now: sentence chunks (a short
# first one for a fast start), each synthesized separately, played in sequence / joined for cache.
import wave as _wave
from pathlib import Path
_long = " ".join(f"To jest zdanie numer {i}, dosyć długie, żeby tekst był naprawdę spory." for i in range(120))
_chunks = piper_stream.split_for_speech(_long)
check("long text: split into sentence chunks that rebuild the text",
      len(_chunks) > 3 and " ".join(_chunks) == _long, f"{len(_chunks)} chunks")
check("long text: first chunk short (fast start), others bounded",
      len(_chunks[0]) <= piper_stream.CHUNK_FIRST and all(len(c) <= piper_stream.CHUNK_SIZE for c in _chunks),
      f"first={len(_chunks[0])} max={max(len(c) for c in _chunks)}")
check("long text: no word is cut",
      all(c[-1] in ".!?…" for c in _chunks[:-1]), str([c[-12:] for c in _chunks[:3]]))
_word = "słowo " * 400   # no sentence end at all → still split, on spaces
_wc = piper_stream.split_for_speech(_word.strip())
check("long text without full stops still splits on word boundaries",
      len(_wc) > 1 and " ".join(_wc) == _word.strip() and all(len(c) <= piper_stream.CHUNK_SIZE for c in _wc),
      f"{len(_wc)} chunks")

_calls15 = []


def _fake_synth15(text, out):
    _calls15.append(len(text))
    with _wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x00" * len(text))   # 1 frame per char → easy to check the join
    return True


_out15 = os.path.join(_tf.mkdtemp(prefix="czytaj-selftest-15-"), "long.wav")
_ok15 = piper_stream.synthesize_long(_long, Path(_out15), synth=_fake_synth15)
with _wave.open(_out15, "rb") as _w15:
    _frames15 = _w15.getnframes()
check("long text: synthesized chunk by chunk into ONE wav (cache gets the whole message)",
      _ok15 and len(_calls15) == len(_chunks) and max(_calls15) <= piper_stream.CHUNK_SIZE
      and _frames15 == sum(len(c) for c in _chunks), f"calls={_calls15[:4]}… frames={_frames15}")
_sh.rmtree(os.path.dirname(_out15), ignore_errors=True)
# Chunked PLAYBACK, with fake synth + player (no sound): chunks play in order; a play that ends
# well before its wav's length (stopped by VolumeDown / a newer read) drops the rest; the whole
# message lands in the read-back cache.
_d15 = _tf.mkdtemp(prefix="czytaj-selftest-15p-")
_played15 = []
_dur15 = {"s": 1.0}


def _fake_synth_p15(text, out):
    with _wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(1000)
        w.writeframes(b"\x00\x00" * int(1000 * _dur15["s"]))
    return True


_o15p = (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream.unlock_audio_routing,
         piper_stream._reserve_channel)
piper_stream.synthesize_warm = _fake_synth_p15
piper_stream.play_blocking = lambda p, raw_rate=None: _played15.append(p.name)
piper_stream.unlock_audio_routing = lambda: None
piper_stream._reserve_channel = lambda p: None
_save15 = os.path.join(_d15, "cached.wav")
os.environ["CZYTAJ_SAVE_WAV"] = _save15
try:
    _rc15 = piper_stream._play_chunked(_long, Path(_d15))   # 1-s chunks: "finished" each time
    _all15 = len(_played15)
    with _wave.open(_save15, "rb") as _w:                    # a COMPLETE read caches the whole message
        _cached15 = _w.getnframes()
    _played15.clear()
    _dur15["s"] = 10.0                                         # 10-s chunks returning at once = stopped
    _rc15b = piper_stream._play_chunked(_long, Path(_d15))     # (a stopped read also stops synthesizing)
finally:
    (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream.unlock_audio_routing,
     piper_stream._reserve_channel) = _o15p
    os.environ.pop("CZYTAJ_SAVE_WAV", None)
check("chunked playback: every chunk plays, in order",
      _rc15 == 0 and _all15 == len(_chunks), f"played {_all15}/{len(_chunks)}")
check("chunked playback: a stop mid-chunk drops the rest",
      _rc15b == 0 and len(_played15) == 1, f"played {len(_played15)} after stop")
check("chunked playback: the whole message is cached for Vol+",
      _cached15 == len(_chunks) * 1000, f"frames={_cached15}")
check("chunked playback: no chunk files left behind",
      sorted(os.listdir(_d15)) == ["cached.wav"], str(sorted(os.listdir(_d15))))
_sh.rmtree(_d15, ignore_errors=True)
check("speech length cap raised for long replies (was 2000 chars)",
      _speak.SPEAK_MAX_CHARS >= 10000, str(getattr(_speak, "SPEAK_MAX_CHARS", None)))

# 16. "Already spoken" is remembered PER WINDOW (Kamil 2026-10-24: random repeated reads) --------
# The spoken-text state was ONE file for all windows: window B's read overwrote it, so window A's
# next Stop no longer matched and re-read A's whole reply (connectiq read 3× in 4 min). Simulated
# with the real _speak_inner; the ledger claim is the "would speak" probe (returns False = no audio).
_o16 = (_speak.STATE_FILE, _speak.current_turn_text, _speak._ledger_claim, _speak.is_active,
        _speak.wait_for_recording_grace, _speak.is_in_call)
_d16 = _tf.mkdtemp(prefix="czytaj-selftest-16-")
_texts16 = {"/x/A.jsonl": ("uA", "Odpowiedź z okna A o profilu zegarka."),
            "/x/B.jsonl": ("uB", "Zupełnie inna odpowiedź z okna B.")}
_spoke16 = []
_speak.STATE_FILE = os.path.join(_d16, "state.json")
_speak.current_turn_text = lambda p: _texts16[p]
_speak._ledger_claim = lambda h: (_spoke16.append(h) or False)
_speak.is_active = lambda *a, **k: True
_speak.wait_for_recording_grace = lambda *a, **k: False
_speak.is_in_call = lambda: False
try:
    _speak._speak_inner("/x/A.jsonl", True, "Stop", "/x")
    _speak._speak_inner("/x/B.jsonl", True, "Stop", "/x")
    _n16 = len(_spoke16)
    _speak._speak_inner("/x/A.jsonl", True, "Stop", "/x")   # A's turn ends again, same text
    check("auto-read: another window's read does not make this window re-read its reply",
          _n16 == 2 and len(_spoke16) == 2, f"reads={len(_spoke16)} (expected 2)")
    _texts16["/x/A.jsonl"] = ("uA2", "Odpowiedź z okna A o profilu zegarka. I nowe zdanie.")
    _spoke16.clear()
    _speak._speak_inner("/x/A.jsonl", True, "Stop", "/x")
    check("auto-read: a window still reads only what is new in its own reply", len(_spoke16) == 1, str(len(_spoke16)))
    _speak.reset_state_atomic("/x/B.jsonl")                     # a new prompt in window B
    check("auto-read: a new prompt clears only its own window's memory",
          _speak.load_turn_state("A.jsonl").get("spoken_text", "").startswith("Odpowiedź z okna A")
          and _speak.load_turn_state("B.jsonl").get("spoken_text") == "", str(_speak.load_state())[:120])
finally:
    (_speak.STATE_FILE, _speak.current_turn_text, _speak._ledger_claim, _speak.is_active,
     _speak.wait_for_recording_grace, _speak.is_in_call) = _o16
    _sh.rmtree(_d16, ignore_errors=True)

# 17. No wake tone races the message on the shared player (Kamil 2026-11-20: every read cut after
# one word / one sentence). The tone was a fire-and-forget `termux-media-player play`; each call
# takes ~2-2.6 s to reach the player, so a tone landing AFTER the message replaced it (0.8 s tone,
# then "No track") — reproduced on the device. Only the message itself may be sent to the player.
_d17 = _tf.mkdtemp(prefix="czytaj-selftest-17-")
_cmds17 = []


class _Proc17:
    returncode = 0
    stdout = ""


def _rec17(argv, *a, **k):
    _cmds17.append(list(argv))
    return _Proc17()


_o17 = (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream._reserve_channel,
        piper_stream.PREHEAT_MARKER, piper_stream._staged_tone, piper_stream.subprocess.Popen,
        piper_stream.subprocess.run)
_tone17 = Path(_d17) / "tone.wav"
_tone17.write_bytes(b"RIFF")
piper_stream.synthesize_warm = _fake_synth_p15
piper_stream.play_blocking = lambda p, raw_rate=None: _cmds17.append(["message", p.name])
piper_stream._reserve_channel = lambda p: None
piper_stream.PREHEAT_MARKER = Path(_d17) / "never-touched.ts"   # stale marker = the cold first press
piper_stream._staged_tone = lambda: _tone17
piper_stream.subprocess.Popen = _rec17
piper_stream.subprocess.run = _rec17
_dur15["s"] = 1.0
try:
    piper_stream._play_chunked(_long, Path(_d17))
finally:
    (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream._reserve_channel,
     piper_stream.PREHEAT_MARKER, piper_stream._staged_tone, piper_stream.subprocess.Popen,
     piper_stream.subprocess.run) = _o17
    _sh.rmtree(_d17, ignore_errors=True)
_extra17 = [c for c in _cmds17 if c[:1] == ["termux-media-player"]]
check("cold read: nothing but the message goes to the player (no racing wake tone)",
      not _extra17 and _cmds17 and _cmds17[0][0] == "message", str(_cmds17[:3]))

# 18. A live read is never queued behind background pre-synth (Kamil 2026-11-24) ---------------
# Live: reads paused 8-14 s between chunk 1 and chunk 2, and one start took 39 s. The one warm
# daemon served requests in lock order, so the Stop hook's precache (often the very same reply)
# held it while the read's next chunk waited. Measured on the device: a 900-char chunk took 8.3 s
# alone and 28.7 s with a precache running. A background request must yield to a live one.
_h18 = _tf.mkdtemp(prefix="czh18-", dir="/tmp")
os.makedirs(os.path.join(_h18, ".claude", "czytaj-flags"))
open(os.path.join(_h18, ".claude", "czytaj-flags", "x.flag"), "w").close()
_r18 = subprocess.run([sys.executable or "python3", "-c", r'''
import json, os, socket, sys, threading, time
sys.path.insert(0, %r)
import piper_server as ps
order = []
class _D:
    stdin = None
    def poll(self): return None
    def wait(self, timeout=None): return 0
ps._spawn_daemon = lambda: _D()
def _fake(d, text, raw, voice=""):
    time.sleep(0.8); order.append(text); return True
ps.synthesize_via_daemon = _fake
def req(text, bg):
    s = socket.socket(socket.AF_UNIX); s.settimeout(30)
    for _ in range(100):
        try:
            s.connect(str(ps.SOCKET_PATH)); break
        except OSError:
            time.sleep(0.1)
    msg = {"text": text, "wav_out": str(ps.RUN_DIR / "x.raw")}
    if bg:
        msg["bg"] = True
    s.sendall(json.dumps(msg).encode() + b"\n\n"); s.recv(4096); s.close()
def client():
    req("live1", False)                                                    # chunk 1 of a read
    t = threading.Thread(target=req, args=("precache", True)); t.start()   # precache comes first...
    time.sleep(0.3)
    req("live2", False)                                                    # ...then chunk 2
    t.join()
    print(json.dumps(order), flush=True)
    os._exit(0)
threading.Thread(target=client, daemon=True).start()
ps.run_server()
''' % HOOK_DIR], env={**os.environ, "HOME": _h18}, capture_output=True, text=True, timeout=60)
try:
    _o18 = json.loads(_r18.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    _o18 = {"err": (_r18.stderr or _r18.stdout)[-200:]}
check("synth server: a live read's next chunk goes before a waiting precache",
      _o18 == ["live1", "live2", "precache"], str(_o18))
_sh.rmtree(_h18, ignore_errors=True)
# The precache must ask as background, in short pieces: a piece already being synthesized can't be
# interrupted, so its length is how long a live read may still wait (300 chars ~ 3 s).
_sent18 = []


def _fake_raw18(text, raw_out, timeout_s=45.0, bg=False, voice=""):
    _sent18.append((len(text), bg))
    Path(raw_out).write_bytes(b"\0\0\0\0" * 10)
    return 22050


_o18b = (piper_server.speak_raw, piper_server.ensure_running)
piper_server.speak_raw, piper_server.ensure_running = _fake_raw18, (lambda: True)
_d18 = _tf.mkdtemp(prefix="czytaj-selftest-18-")
try:
    piper_stream.synthesize_warm(_long[:1000], Path(_d18) / "pre.wav", bg=True)
except TypeError as _e18:
    _sent18.append(("no-bg", str(_e18)[:60]))
finally:
    piper_server.speak_raw, piper_server.ensure_running = _o18b
    _sh.rmtree(_d18, ignore_errors=True)
check("precache: synthesizes as background, in pieces of at most 300 chars",
      _sent18 and all(b is True and n <= 300 for n, b in _sent18), str(_sent18[:6]))
_src18 = open(os.path.join(HOOK_DIR, "_speak.py")).read()
check("precache: precache_turn asks for background synthesis",
      "synthesize_warm(speakable, Path(tmp), bg=True)" in _src18)

# 18b. Background synth never falls back to the COLD one-shot (Kamil 2026-11-25) --------------
# Live 14:44-14:49: precaches waiting behind live reads timed out at the daemon and each fell to
# the cold one-shot piper (60 s, full CPU). Several ran at once: a read's first chunk took 49 s,
# termux-media-player timed out, four Vol+ presses gave silence. A precache is best-effort: no
# daemon → no cache, never a cold synth that starves the live read.
_cold18 = []
_o18c = (piper_server.speak_raw, piper_server.ensure_running, piper_stream.synthesize_one_shot)
piper_server.speak_raw = lambda *a, **k: None                       # daemon busy / timed out
piper_server.ensure_running = lambda: True
piper_stream.synthesize_one_shot = lambda t, o: _cold18.append(len(t)) or True
_d18c = _tf.mkdtemp(prefix="czytaj-selftest-18c-")
try:
    _r18c = piper_stream.synthesize_warm(_long[:1000], Path(_d18c) / "pre.wav", bg=True)
    _r18f = piper_stream.synthesize_warm("Krótko.", Path(_d18c) / "live.wav")   # a live read still may
finally:
    piper_server.speak_raw, piper_server.ensure_running, piper_stream.synthesize_one_shot = _o18c
    _sh.rmtree(_d18c, ignore_errors=True)
check("precache: a busy daemon makes it give up, never a cold one-shot synth",
      _r18c is False and _cold18 == [len("Krótko.")], f"result={_r18c} cold={_cold18}")
# Live 14:30-14:40: JOIN-FAIL — a precache's finished pieces (<name>.wav.<pid>.tmp.partN.wav) end in
# .wav, so another process's cache eviction counted them as old cached messages and deleted them.
_d18e = _tf.mkdtemp(prefix="czytaj-selftest-18e-")
_o18e = _speak._readback_session_dir
_speak._readback_session_dir = lambda s: _d18e
try:
    _part = os.path.join(_d18e, "abc.wav.123.tmp.part0.wav")
    open(_part, "wb").close()
    os.utime(_part, (_t.time() - 60, _t.time() - 60))                 # the oldest file in the dir
    for _i in range(_speak.READBACK_CACHE_MAX + 2):
        open(os.path.join(_d18e, f"m{_i}.wav"), "wb").close()
    _speak._readback_cache_evict("s")
    _left18 = sorted(os.listdir(_d18e))
finally:
    _speak._readback_session_dir = _o18e
    _sh.rmtree(_d18e, ignore_errors=True)
check("cache eviction keeps a precache's pieces still being synthesized",
      "abc.wav.123.tmp.part0.wav" in _left18 and sum(f.startswith("m") for f in _left18) == _speak.READBACK_CACHE_MAX,
      str(_left18))

# 18c. The warm daemon may write where czytaj keeps its audio (Kamil 2026-11-25) -----------------
# Since 06-16 the read-back cache and the audio scratch dir live in the TERMUX home .cache, but the
# server only allowed wav_out under ITS home (/root when a PRoot client spawned it), /tmp, RUN_DIR →
# {"error":"path"} → every live chunk and precache fell back to the cold one-shot piper (CPU-heavy,
# slow; several at once starved playback). Found by spying speak_raw on a live precache.
_safe18 = {p: piper_server._wav_out_safe(os.path.join(d, "x.srv.raw"))
           for p, d in (("readback", cz.READBACK_CACHE_DIRS[0]), ("scratch", cz.AUDIO_SCRATCH_DIRS[0]))}
check("synth server: may write into the read-back cache and audio scratch dirs",
      all(_safe18.values()), str(_safe18))
check("synth server: still refuses an arbitrary path", not piper_server._wav_out_safe("/etc/czytaj-x.raw"))

# 19. Press dot: the keyboard knows when the sound of a Vol+ read started (Kamil 2026-11-24) ----
# A cache-MISS read takes seconds to synthesize; the keyboard shows a dot from the press and asks
# /started until the sound starts (AUDIO-START after the press) or the read died on its way.
_d19 = _tf.mkdtemp(prefix="czytaj-selftest-19-")
_o19 = (vw.AUDIO_START_STAMP, vw.is_readback_playing, vw.read_message_back, dict(vw._miss))
vw.AUDIO_START_STAMP = os.path.join(_d19, "audio-start.ts")
vw.is_readback_playing = lambda: False
try:
    open(vw.AUDIO_START_STAMP, "w").close()
    os.utime(vw.AUDIO_START_STAMP, (_t.time() - 30, _t.time() - 30))   # an older read's start
    vw._miss.update(t=_t.time(), pending=True)                          # the press (202)
    _w19 = vw._started()
    Path(vw.AUDIO_START_STAMP).touch()                                  # piper_stream AUDIO-START
    _s19 = vw._started()
    vw.read_message_back = lambda n: (_ for _ in ()).throw(RuntimeError("no transcript"))
    vw._miss.update(t=_t.time() + 5, pending=True)                     # a new press that fails
    try:
        vw._read_back_miss(1)
    except RuntimeError:
        pass
    _f19 = vw._started()
finally:
    vw.AUDIO_START_STAMP, vw.is_readback_playing, vw.read_message_back, _m19 = _o19
    vw._miss.clear(); vw._miss.update(_m19)
    _sh.rmtree(_d19, ignore_errors=True)
check("press dot: waiting while synthesizing (an older read's start doesn't count)",
      _w19 == {"started": False, "alive": True, "gap": False, "paused": vw._paused}, str(_w19))
check("press dot: started once the sound of this press starts", _s19["started"] is True, str(_s19))
check("press dot: a read that died on its way ends the wait",
      _f19 == {"started": False, "alive": False, "gap": False, "paused": vw._paused}, str(_f19))

# 19b. A cache HIT the keyboard plays itself stops Termux's read first (live 2026-12-06: two reads at
# once). The kill of our read-back child came BEFORE the "is Termux playing?" check, which then said
# no (the child was gone, the heartbeat older than its window) → the Termux player kept talking.
_o19b = (vw._stop_previous_readback, vw._czytaj_audio_playing, vw._media)
_st19b = {"alive": True}; _calls19b = []
vw._czytaj_audio_playing = lambda: _st19b["alive"]
vw._stop_previous_readback = lambda stop_player=True: _st19b.update(alive=False)
vw._media = lambda cmd: _calls19b.append(cmd)
try:
    vw._stop_termux_audio()
    for _i in range(50):
        if _calls19b:
            break
        _t.sleep(0.02)
finally:
    vw._stop_previous_readback, vw._czytaj_audio_playing, vw._media = _o19b
check("cache HIT for the keyboard: the Termux read playing now is stopped", _calls19b == ["stop"], str(_calls19b))


# 20. Dot in the silence between chunks (Kamil 2026-11-25) -------------------------------------
# A long read plays in chunks with 2-3 s of silence between them (and longer if the next chunk is
# still synthesizing). The dot shows in that silence: piper_stream marks a gap after every chunk
# but the last, the next AUDIO-START ends it; the watcher reports it on /started.
_d20 = _tf.mkdtemp(prefix="czytaj-selftest-20-")
_gap20 = os.path.join(_d20, "gap.ts")
_seen20 = []


def _play20(p, raw_rate=None):
    _seen20.append(os.path.exists(_gap20))
    try:
        os.unlink(_gap20)
    except OSError:
        pass


_o20 = (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream._reserve_channel,
        getattr(piper_stream.cz, "AUDIO_GAP_STAMP", None))
piper_stream.synthesize_warm = _fake_synth_p15
piper_stream.play_blocking = _play20
piper_stream._reserve_channel = lambda p: None
piper_stream.cz.AUDIO_GAP_STAMP = _gap20
_dur15["s"] = 1.0
try:
    piper_stream._play_chunked(_long, Path(_d20))
    _after20 = os.path.exists(_gap20)
finally:
    (piper_stream.synthesize_warm, piper_stream.play_blocking, piper_stream._reserve_channel,
     piper_stream.cz.AUDIO_GAP_STAMP) = _o20
check("chunk gap: marked between chunks, not before the first or after the last",
      _seen20 == [False] + [True] * (len(_chunks) - 1) and not _after20, f"{_seen20} after={_after20}")
_o20w = (getattr(vw, "AUDIO_START_STAMP", None), getattr(vw, "AUDIO_GAP_STAMP", None), vw.is_readback_playing, dict(vw._miss))
vw.AUDIO_START_STAMP = os.path.join(_d20, "start.ts")
vw.AUDIO_GAP_STAMP = _gap20
vw.is_readback_playing = lambda: True
try:
    _now20 = _t.time()
    vw._miss.update(t=_now20 - 10, pending=False)
    for _f, _age in ((vw.AUDIO_START_STAMP, 6), (_gap20, 4)):   # chunk 1 started, then ended
        open(_f, "w").close(); os.utime(_f, (_now20 - _age, _now20 - _age))
    _g20 = vw._started()
    os.utime(vw.AUDIO_START_STAMP, (_now20 - 1, _now20 - 1))   # chunk 2 sounds
    _p20 = vw._started()
finally:
    vw.AUDIO_START_STAMP, vw.AUDIO_GAP_STAMP, vw.is_readback_playing, _m20 = _o20w
    vw._miss.clear(); vw._miss.update(_m20)
    _sh.rmtree(_d20, ignore_errors=True)
check("chunk gap: /started says gap in the silence, not once the next chunk sounds",
      _g20.get("gap") is True and _p20.get("gap") is False and _p20.get("started") is True, f"{_g20} {_p20}")
# The keyboard's car wake lets a paused read give the car its radio back (2026-12-06): /started says paused.
_o20p = vw._paused
try:
    vw._paused = True;  _q20 = vw._started()
    vw._paused = False; _r20 = vw._started()
finally:
    vw._paused = _o20p
check("/started reports Vol− pause for the keyboard's car wake",
      _q20.get("paused") is True and _r20.get("paused") is False, f"{_q20} {_r20}")

# 21. A slow `termux-media-player info` does not end the playback (Kamil 2026-11-26) -------------
# Live: reads stopped after a half / a third ("CHUNKED interrupted after 2 of 4", no key pressed).
# `info` takes 3.8-4.2 s idle and 6.1-6.9 s while a synth runs (measured) — past its 5 s timeout,
# and a timeout counted as "finished": the rest of the read was dropped. Only the player saying
# it has no track ends a play early; an unanswered poll just polls again (bounded by the wav length).
_d21 = _tf.mkdtemp(prefix="czytaj-selftest-21-")
_wav21 = Path(_d21) / "m.wav"
with _wave.open(str(_wav21), "wb") as _w:
    _w.setnchannels(1); _w.setsampwidth(2); _w.setframerate(1000); _w.writeframes(b"\x00\x00" * 1500)
_info21 = []
_answers21 = ["timeout", "timeout", "Status: Playing", "No track currently!"]


class _R21:
    def __init__(self, out):
        self.stdout, self.returncode = out, 0


def _run21(argv, *a, **k):
    if argv[:2] == ["termux-media-player", "info"]:
        _info21.append(1)
        ans = _answers21[min(len(_info21), len(_answers21)) - 1]
        if ans == "timeout":
            raise subprocess.TimeoutExpired(argv, k.get("timeout", 5))
        return _R21(ans)
    return _R21("")


_o21 = (piper_stream.subprocess.run, piper_stream.PLAYING_MARKER, piper_stream.PREHEAT_MARKER,
        piper_stream.KEYPAUSE_STATE, piper_stream._vt_recording, cz.AUDIO_START_STAMP)
piper_stream.subprocess.run = _run21
piper_stream.PLAYING_MARKER = Path(_d21) / "playing"
piper_stream.PREHEAT_MARKER = Path(_d21) / "preheat"
piper_stream.KEYPAUSE_STATE = Path(_d21) / "never-paused"
piper_stream._vt_recording = lambda: False
cz.AUDIO_START_STAMP = os.path.join(_d21, "start.ts")
try:
    piper_stream._play_via_termux_blocking(_wav21)
finally:
    (piper_stream.subprocess.run, piper_stream.PLAYING_MARKER, piper_stream.PREHEAT_MARKER,
     piper_stream.KEYPAUSE_STATE, piper_stream._vt_recording, cz.AUDIO_START_STAMP) = _o21
    _sh.rmtree(_d21, ignore_errors=True)
check("playback: an unanswered `info` poll is retried; only 'no track' ends the play",
      len(_info21) == 4, f"info polls={len(_info21)}")


# 22. Keyboard-played reads + waiting for the message being written (Kamil 2026-12-06) ----------
# "No sound, then two reads at once": Termux:API calls take 3-7 s and a `stop` was cut at 4 s. A
# stream=1 keyboard plays every key-press read itself, chunk by chunk from /chunk. And Vol+ while
# Claude still writes waits for that new message instead of reading the previous one.
import _speak as _sp22
_d22 = _tf.mkdtemp(prefix="czytaj-selftest-22-")
def _tr22(name, entries, age=0.0):
    p = os.path.join(_d22, name + ".jsonl")
    with open(p, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    if age:
        os.utime(p, (_t.time() - age, _t.time() - age))
    return p
_A22 = lambda sr, kinds=("text",): {"type": "assistant", "message": {"stop_reason": sr,
        "content": [{"type": k, "text": "x"} if k == "text" else {"type": k} for k in kinds]}}
_U22 = lambda content: {"type": "user", "message": {"content": content}}
_w22 = {
    "done": _sp22.claude_writing(_tr22("done", [_U22("hi"), _A22("end_turn")])),
    "prompt": _sp22.claude_writing(_tr22("prompt", [_A22("end_turn"), _U22("next question")])),
    "tool": _sp22.claude_writing(_tr22("tool", [_U22("q"), _A22("tool_use", ("text", "tool_use"))])),
    "result": _sp22.claude_writing(_tr22("result", [_A22("tool_use"), _U22([{"type": "tool_result"}])])),
    "interrupt": _sp22.claude_writing(_tr22("intr", [_A22("tool_use"), _U22([{"type": "text", "text": "[Request interrupted by user]"}])])),
    "stale": _sp22.claude_writing(_tr22("stale", [_U22("q")], age=3600)),
    "meta-skip": _sp22.claude_writing(_tr22("meta", [_A22("end_turn"), {"type": "user", "isMeta": True, "message": {"content": "caveat"}}])),
}
check("writing: a prompt / tool step without an answer yet = Claude writing; an answer, interrupt or old transcript = not",
      _w22 == {"done": False, "prompt": True, "tool": True, "result": True, "interrupt": False, "stale": False,
               "meta-skip": False}, str(_w22))

# synth_chunks_to_dir: parts appear in order, `total` first, whole message saved to the cache
_sd22 = Path(_d22) / "stream"; _sd22.mkdir()
_save22 = os.path.join(_d22, "cache.wav")
def _fake_synth22(text, out, bg=False):
    with _wave.open(str(out), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"\x01\x00" * 2400)
    return True
_o22 = (piper_stream.synthesize_warm, os.environ.get("CZYTAJ_SAVE_WAV"))
piper_stream.synthesize_warm = _fake_synth22
os.environ["CZYTAJ_SAVE_WAV"] = _save22
try:
    _rc22 = piper_stream.synth_chunks_to_dir("Zdanie pierwsze. " * 40 + "Koniec.", _sd22)
finally:
    piper_stream.synthesize_warm = _o22[0]
    if _o22[1] is None:
        os.environ.pop("CZYTAJ_SAVE_WAV", None)
    else:
        os.environ["CZYTAJ_SAVE_WAV"] = _o22[1]
_parts22 = sorted(x.name for x in _sd22.glob("part-*.wav"))
_tot22 = int((_sd22 / "total").read_text())
check("keyboard stream: every chunk lands as part-NNN.wav and the whole read goes to the cache",
      _rc22 == 0 and _tot22 >= 2 and len(_parts22) == _tot22 and os.path.getsize(_save22) > 44,
      f"rc={_rc22} total={_tot22} parts={_parts22}")

# /chunk: serves a ready chunk, 204 past the last, 410 once replaced, 500 on a failed synth
_ok22 = dict(vw._kbs)
try:
    vw._kbs.update(id=7, dir=str(_sd22), proc=None, waiting=False, busy=False)
    _c0 = vw._chunk({"id": "7", "i": "0"})[0]
    _cend = vw._chunk({"id": "7", "i": str(_tot22)})[0]
    _cold = vw._chunk({"id": "6", "i": "0"})[0]
    (_sd22 / "failed").touch(); (_sd22 / "total").unlink()
    _cfail = vw._chunk({"id": "7", "i": str(_tot22 + 3)})[0]
finally:
    vw._kbs.clear(); vw._kbs.update(_ok22)
check("/chunk: 200 a ready chunk, 204 past the last, 410 a replaced stream, 500 a failed synth",
      (_c0, _cend, _cold, _cfail) == (200, 204, 410, 500), str((_c0, _cend, _cold, _cfail)))

# /press stream=1: MISS → 202 {stream}; Claude writing → 202 waiting; 2nd Vol+ while waiting →
# the newest now (no wait); Vol− cancels a stream on its way; Termux never plays.
_calls22 = []
_o22pth = vw.turn_has_text; vw.turn_has_text = lambda path="": False
_o22p = (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
         dict(vw._kbs), vw._readback_n, vw._last_read_ts, vw.read_message_back)
vw.readback_cached_wav = lambda n: ""
vw._czytaj_audio_playing = lambda: False
_o22pv = vw.readback_preview
vw.readback_preview = lambda n: {"n": n}
vw.read_message_back = lambda n: _calls22.append(("TERMUX", n))
def _start22(n, wait_new):
    _calls22.append((n, wait_new))
    vw._kbs.update(waiting=wait_new, busy=True)
    return 42
vw._kb_stream_start = _start22
try:
    vw._kbs.update(waiting=False, busy=False); vw._last_read_ts = 0.0
    vw.claude_writing = lambda path="": False
    _r1 = vw._press("up", "termux", False, stream=True)
    vw._kbs.update(waiting=False, busy=False); vw._last_read_ts = 0.0
    vw.claude_writing = lambda path="": True
    _r2 = vw._press("up", "termux", False, stream=True)
    _r3 = vw._press("up", "termux", False, stream=True)          # still waiting → read now
    vw._kbs.update(waiting=False, busy=True)
    _r4 = vw._press("down", "termux", False, stream=True)
    _cancelled = not vw._kbs["busy"]
finally:
    (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
     _k22, vw._readback_n, vw._last_read_ts, vw.read_message_back) = _o22p
    vw.turn_has_text = _o22pth
    vw._kbs.clear(); vw._kbs.update(_k22)
    vw.readback_preview = _o22pv
    _sh.rmtree(_d22, ignore_errors=True)
check("/press stream=1: MISS → keyboard stream; Claude writing → waits; 2nd Vol+ → now; Vol− cancels; Termux never plays",
      _r1[0] == 202 and json.loads(_r1[1]) == {"stream": 42, "preview": {"n": 1}}
      and _r2[0] == 202 and json.loads(_r2[1]) == {"stream": 42, "waiting": True, "preview": {"n": 1}}
      and _r3[0] == 202 and _calls22 == [(1, False), (1, True), (1, False)]
      and _r4[0] == 204 and _cancelled,
      f"{_r1} {_r2} {_r3} {_r4} calls={_calls22} cancelled={_cancelled}")


# 23. The keyboard's card: what is on its way, swiped through (Kamil 2026-12-07) ----------------
# A 202 carries a preview (head of the n-th message back + its older/newer neighbours); /preview?n=
# serves one with no side effects; key=at&n= reads the swiped-to message and the scrub follows it.
_long23 = _sp22.preview_head("słowo " * 200)
_h23b = _sp22.preview_head("Pierwsze zdanie. Drugie **zdanie**! Trzecie zdanie.")
check("preview: the first two sentences without markdown, a long one cut at a word with …",
      _h23b == "Pierwsze zdanie. Drugie zdanie!" and len(_long23) <= _sp22.PREVIEW_CHARS + 1
      and _long23.endswith("\u2026") and not _long23[:-1].endswith(" "),
      f"{_h23b!r} len={len(_long23)}")
# the queue holds replies to Kamil, not notes between tool calls (2026-12-12)
_tdir = _tf.mkdtemp(prefix="czytaj-selftest-replies-", dir=os.path.expanduser("~/.claude"))
_tp = os.path.join(_tdir, "t.jsonl")
def _a(mid, stop, *blocks):
    return json.dumps({"type": "assistant", "message": {"id": mid, "stop_reason": stop, "content": list(blocks)}})
_T = lambda t: {"type": "text", "text": t}
_U = lambda n: {"type": "tool_use", "name": n, "input": {}}
with open(_tp, "w") as _f:
    _f.write("\n".join([
        json.dumps({"type": "user", "message": {"content": "pytanie"}}),
        _a("m1", "tool_use", _T("Sprawdzam plik.")), _a("m1", "tool_use", _U("Bash")),
        _a("m2", "tool_use", _T("Długa notatka. " * 40)), _a("m2", "tool_use", _U("Bash")),
        _a("m3", "tool_use", _T("Którą wersję?")), _a("m3", "tool_use", _U("AskUserQuestion")),
        _a("m4", "end_turn", _T("Odpowiedź dla Kamila.")),
        _a("m5", "tool_use", _T("Let me check the next file.")), _a("m5", "tool_use", _U("Read")),
        _a("m6", "tool_use", _T("Kamil: krótko, ale do Ciebie.")), _a("m6", "tool_use", _U("Bash")),
        _a("m7", "tool_use", {"type": "tool_use", "name": "Bash", "input": {"command":
            "python3 ~/.claude/hooks/czytaj/do_kamila.py <<'EOF'\nKamil: przez narzędzie.\nDruga linia.\nEOF"}}),
        _a("m8", "tool_use", {"type": "tool_use", "name": "Bash", "input": {"command":
            "cd x && cat > do_kamila.py <<'EOF'\nprint('kod')\nEOF"}}),
    ]) + "\n")
_rt = _sp22._turn_texts(_tp)
check("queue: replies, long notes, questions, „Kamil:” and do_kamila.py — short notes between tool calls left out",
      len(_rt) == 5 and _rt[0].startswith("Długa notatka") and _rt[1] == "Którą wersję?"
      and _rt[2] == "Odpowiedź dla Kamila." and _rt[3] == "Kamil: krótko, ale do Ciebie."
      and _rt[4] == "Kamil: przez narzędzie.\nDruga linia.", repr([x[:20] for x in _rt]))
import shutil as _sh; _sh.rmtree(_tdir, ignore_errors=True)
_o23 = (_sp22._resolve_active_transcript, _sp22._turn_texts, _sp22.claude_writing)
_sp22.claude_writing = lambda path="", now=None: True
_sp22._resolve_active_transcript = lambda: "/x.jsonl"
_sp22._turn_texts = lambda p: ["Najstarsza.", "Środkowa.", "Najnowsza."]
try:
    _p1 = _sp22.readback_preview(1); _p3 = _sp22.readback_preview(9)
    _sp22._turn_texts = lambda p: []
    _p0 = _sp22.readback_preview(1)
finally:
    _sp22._resolve_active_transcript, _sp22._turn_texts, _sp22.claude_writing = _o23
check("preview: n-th back with older/newer neighbours, clamped; an empty session = n 0",
      _p1 == {"n": 1, "count": 3, "text": "Najnowsza.", "older": "Środkowa.", "newer": "", "writing": True}
      and _p3 == {"n": 3, "count": 3, "text": "Najstarsza.", "older": "", "newer": "Środkowa.", "writing": True}
      and _p0["n"] == 0, f"{_p1} {_p3} {_p0}")
_calls23 = []
_o23pth = vw.turn_has_text; vw.turn_has_text = lambda path="": False
_o23p = (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
         dict(vw._kbs), vw._readback_n, vw._last_read_ts, vw.readback_preview)
vw.readback_cached_wav = lambda n: ""
vw._czytaj_audio_playing = lambda: False
vw.claude_writing = lambda path="": True   # key=at never waits, even while Claude writes
vw.readback_preview = lambda n: {"n": n}
vw._kb_stream_start = lambda n, wait_new: (_calls23.append((n, wait_new)), 43)[1]
try:
    _ra = vw._press("at", "termux", False, stream=True, at=4)
    _scrub_after = vw._readback_n
    vw.readback_preview = lambda n: (_ for _ in ()).throw(OSError("boom"))
    _rb = vw._press("at", "termux", False, stream=True, at=2)
finally:
    (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
     _k23, vw._readback_n, vw._last_read_ts, vw.readback_preview) = _o23p
    vw.turn_has_text = _o23pth
    vw._kbs.clear(); vw._kbs.update(_k23)
_wav23 = os.path.join(_tf.mkdtemp(prefix="czytaj-selftest-23-"), "hit.wav")
with open(_wav23, "wb") as _f23:
    _f23.write(b"RIFFwav")
_o23h = (vw.readback_cached_wav, vw.readback_preview, vw._czytaj_audio_playing, dict(vw._kbs), vw._readback_n,
         vw._last_read_ts)
vw.readback_cached_wav = lambda n: _wav23
vw.readback_preview = lambda n: {"n": n, "text": "Zdanie ż."}
vw._czytaj_audio_playing = lambda: False
try:
    _rh = vw._press("at", "termux", False, stream=True, at=3)
finally:
    (vw.readback_cached_wav, vw.readback_preview, vw._czytaj_audio_playing, _k23h, vw._readback_n,
     vw._last_read_ts) = _o23h
    vw._kbs.clear(); vw._kbs.update(_k23h)
    _sh.rmtree(os.path.dirname(_wav23), ignore_errors=True)
check("cache HIT: the wav comes with its preview (the card stays ≥5 s), ASCII-safe for a header",
      _rh[0] == 200 and _rh[1] == b"RIFFwav" and _rh[2] == {"n": 3, "text": "Zdanie ż."}
      and json.dumps(_rh[2]).isascii(), str(_rh))
# Claude writing: Vol+ after a pause and the card's at=0 wait for that message; at=K never waits
_calls23w = []
_o23wth = vw.turn_has_text; vw.turn_has_text = lambda path="": False
_o23w = (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
         dict(vw._kbs), vw._readback_n, vw._last_read_ts, vw.readback_preview)
vw.readback_cached_wav = lambda n: ""
vw._czytaj_audio_playing = lambda: False
vw.claude_writing = lambda path="": True
vw.readback_preview = lambda n: {"n": n}
def _start23w(n, wait_new):
    _calls23w.append((n, wait_new)); vw._kbs.update(waiting=False, busy=False); return 44
vw._kb_stream_start = _start23w
try:
    _rp = vw._press("up", "termux", True, paused=True, stream=True)
    _r0 = vw._press("at", "termux", False, stream=True, at=0)
    vw.claude_writing = lambda path="": False
    _r0done = vw._press("at", "termux", False, stream=True, at=0)
finally:
    (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
     _k23w, vw._readback_n, vw._last_read_ts, vw.readback_preview) = _o23w
    vw.turn_has_text = _o23wth
    vw._kbs.clear(); vw._kbs.update(_k23w)
check("Claude writing: Vol+ after a pause and the card's at=0 wait for the new message; at=0 once written = the newest",
      _rp[0] == 202 and json.loads(_rp[1]).get("waiting") is True
      and _r0[0] == 202 and json.loads(_r0[1]).get("waiting") is True
      and _r0done[0] == 202 and "waiting" not in json.loads(_r0done[1])
      and _calls23w == [(1, True), (1, True), (1, False)],
      f"{_rp} {_r0} {_r0done} calls={_calls23w}")
check("key=at: reads the swiped-to message (no wait), the scrub follows it, a broken preview never fails the press",
      _ra[0] == 202 and json.loads(_ra[1]) == {"stream": 43, "preview": {"n": 4}} and _scrub_after == 4
      and _rb[0] == 202 and json.loads(_rb[1]) == {"stream": 43, "preview": {}}
      and _calls23 == [(4, False), (2, False)], f"{_ra} {_rb} scrub={_scrub_after} calls={_calls23}")

# 24. A message Claude sent mid-turn (before going on with tools) is read at once, not waited past
# (Kamil 2026-12-08) ---------------------------------------------------------------------------
_d24 = _tf.mkdtemp(prefix="czytaj-selftest-24-")
def _tr24(name, entries):
    p = os.path.join(_d24, name + ".jsonl")
    with open(p, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return p
_A24 = lambda *blocks: {"type": "assistant", "message": {"stop_reason": "tool_use", "content": list(blocks)}}
_U24 = lambda content: {"type": "user", "message": {"content": content}}
_TX = {"type": "text", "text": "Sprawdzam, co zajmuje miejsce."}
_TU = {"type": "tool_use"}
_TR = [{"type": "tool_result"}]
_h24 = {
    "text-then-tools": _sp22.turn_has_text(_tr24("a", [_U24("q"), _A24(_TX), _A24(_TU), _U24(_TR), _A24(_TU), _U24(_TR)])),
    "tools-only": _sp22.turn_has_text(_tr24("b", [_A24(_TX), _U24("q"), _A24(_TU), _U24(_TR)])),
    "just-prompted": _sp22.turn_has_text(_tr24("c", [_A24(_TX), _U24("q")])),
    "blank-text": _sp22.turn_has_text(_tr24("d", [_U24("q"), _A24({"type": "text", "text": "  "}), _A24(_TU)])),
    "meta-skipped": _sp22.turn_has_text(_tr24("e", [_U24("q"), _A24(_TX), {"type": "user", "isMeta": True, "message": {"content": "x"}}])),
    "missing": _sp22.turn_has_text(os.path.join(_d24, "none.jsonl")),
    "text-past-1MB": _sp22.turn_has_text(_tr24("f", [_U24("q"), _A24(_TX), _A24(_TU)]
                                              + [_U24([{"type": "tool_result", "content": "x" * 300000}])] * 4)),
}
_sh.rmtree(_d24, ignore_errors=True)
check("turn_has_text: a message sent this turn counts past tool steps; the previous turn's or a blank one does not",
      _h24 == {"text-then-tools": True, "tools-only": False, "just-prompted": False, "blank-text": False,
               "meta-skipped": True, "missing": False, "text-past-1MB": True}, str(_h24))
_calls24 = []
_o24 = (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
        dict(vw._kbs), vw._readback_n, vw._last_read_ts, vw.readback_preview, vw.turn_has_text)
vw.readback_cached_wav = lambda n: ""
vw._czytaj_audio_playing = lambda: False
vw.claude_writing = lambda path="": True
vw.turn_has_text = lambda path="": True
vw.readback_preview = lambda n: {"n": n}
def _start24(n, wait_new):
    _calls24.append((n, wait_new)); vw._kbs.update(waiting=False, busy=False); return 45
vw._kb_stream_start = _start24
try:
    vw._kbs.update(waiting=False, busy=False); vw._last_read_ts = 0.0
    _s1 = vw._press("up", "termux", False, stream=True)
    _s2 = vw._press("up", "termux", True, paused=True, stream=True)
    _s3 = vw._press("at", "termux", False, stream=True, at=0)   # the card's "Claude pisze" slot still waits
finally:
    (vw.readback_cached_wav, vw._kb_stream_start, vw.claude_writing, vw._czytaj_audio_playing,
     _k24, vw._readback_n, vw._last_read_ts, vw.readback_preview, vw.turn_has_text) = _o24
    vw._kbs.clear(); vw._kbs.update(_k24)
check("Claude writing after a message this turn: Vol+ (and Vol+ after a pause) reads it now; at=0 waits for the next",
      "waiting" not in json.loads(_s1[1]) and "waiting" not in json.loads(_s2[1])
      and json.loads(_s3[1]).get("waiting") is True
      and _calls24 == [(1, False), (1, False), (1, True)], f"{_s1} {_s2} {_s3} calls={_calls24}")

# 25. Source "Sztab" (Kamil 2026-12-09): the Terminator's morning report, night cards and the loops'
# questions, read in the car. Variants = the Sztab page's dogOpcje (cases from .dog_opcje_smoke.js).
import sztab as _sz
_lit25 = lambda x: ",".join(o["lit"] + ("*" if o["polecane"] else "") for o in x)
_q25 = ("TTA / niepodpisane deale (FB-fce7fe72): czy robotnicy mają widzieć deale niepodpisane? A (polecam) — "
        "zostają widoczne dla biura, ale bez ✅ i poza zakładką Montaż; B — niepodpisane widzą tylko Kamil i Paweł G.; "
        "C — niepodpisane znikają z TTA całkiem (godziny sprzedaży na „Nie związane”). Oraz: na który projekt przenieść 13,5 h Piotra?")
_o25 = _sz.dog_opcje(_q25)
_o25b = _sz.dog_opcje("ZOHO SIGN — wariant A wymaga TESTU. Wybierz: (A) wystawiasz testowy request (B) robie na zywym. Czy moge?")
_o25c = _sz.dog_opcje("A — tak; B — nie, zostaw. Uwaga: A — to tylko przypomnienie")
check("sztab: A/B/C found like the Sztab page (recommended, (A) form, last run, none without A)",
      _lit25(_o25) == "A*,B,C" and _o25[1]["opis"] == "niepodpisane widzą tylko Kamil i Paweł G"
      and _o25[2]["opis"] == "niepodpisane znikają z TTA całkiem (godziny sprzedaży na „Nie związane”)"
      and [o["opis"] for o in _o25b] == ["wystawiasz testowy request", "robie na zywym"]
      and [o["opis"] for o in _o25c] == ["tak", "nie, zostaw"]
      and _sz.dog_opcje("A — tylko; B — ten. Potem A — x; B — y")[0]["opis"] == "x"
      and all(_sz.dog_opcje(t) == [] for t in ("Opcja (A) jest jedyna.", "Punkt B — coś; punkt C — coś innego", "", None))
      and _sz.odpowiedz_z_wyboru(_q25, "A", " Piotr ") == "A — zostają widoczne dla biura, ale bez ✅ i poza zakładką Montaż. Dopisek: Piotr"
      and _sz.odpowiedz_z_wyboru(_q25, "D") == "", f"{_o25} {_o25b} {_o25c}")
_data25 = {
    "raport": {"data": "2026-12-09", "stan": "uwaga", "podsumowanie": "Skasuj stare wersje",
               "sekcje": [{"tytul": "Noc Terminatora", "akapity": [{"tekst": "Bez zmian od wczoraj"}]},
                          {"tytul": "Pusta", "akapity": []}]},
    "aktualizacja": None,
    "karty": [{"id": "NOC-1", "naglowek": "Naprawić licznik?", "scenariusz": "Ola tworzy 2 wyceny",
               "pytanie": "Czy liczyć osobno?", "tak": "Tak, osobno"}],
    "cqPytania": [{"id": "CQ-1", "naglowek": "Krzywa gotówki", "projekt": "Terminator",
                   "tekst": "Deal bez daty. Przykład: umowa 100 000 → tydzień 0. A (polecam) — oba poza krzywą; B — oba w tygodniu 0."},
                  {"id": "CQ-2", "naglowek": "Zalecam testowy dokument. Tak = wystawiasz. Nie = ręcznie.", "tekst": "x"},
                  {"id": "CQ-3", "naglowek": "Podaj rok", "tekst": "Podaj rok."}, {"naglowek": "bez id"}],
}
_it25 = _sz.items(_data25)
_sp25 = [i["speak"] for i in _it25]
check("sztab: report first, then night cards, then questions — header, example, variants, said as words",
      [i["kind"] for i in _it25] == ["raport", "karta", "cq", "cq", "cq"]
      and _sp25[0].startswith("Raport poranny z 9 grudnia. Stan: uwaga. Skasuj stare wersje. Noc Terminatora. Bez zmian od wczoraj.")
      and "Pusta" not in _sp25[0]
      and "Przykład: Ola tworzy 2 wyceny." in _sp25[1] and "Tak: Tak, osobno. Nie: Odrzucam." in _sp25[1]
      and [o["decyzja"] for o in _it25[1]["opcje"]] == ["approved", "rejected"]
      and _sp25[2].startswith("Pytanie 1 z 3, Terminator. Krzywa gotówki.")
      and "Przykład: umowa 100 000, potem tydzień 0." in _sp25[2]
      and "Warianty. A, polecany: oba poza krzywą. B: oba w tygodniu 0." in _sp25[2]
      and "Tak: wystawiasz." in _sp25[3] and _sp25[3].endswith("Odpowiedz tak albo nie.")
      and _sp25[4].endswith("Bez wariantów, odpowiedź własnymi słowami.")
      and "=" not in " ".join(_sp25) and "→" not in " ".join(_sp25), "\n".join(_sp25))
_pv25 = _sz.preview(_it25, 2, "cached")
check("sztab: card preview — older = next item, newer = previous, variants for the answer",
      _pv25["n"] == 2 and _pv25["count"] == 5 and _pv25["text"] == "Naprawić licznik?"
      and _pv25["older"] == "Krzywa gotówki" and _pv25["newer"] == "Raport poranny, 9 grudnia — Skasuj stare wersje"
      and _pv25["src"] == "sztab" and [o["lit"] for o in _pv25["opcje"]] == ["A", "B"]
      and _sz.preview([], 3)["count"] == 0 and _sz.preview(_it25, 99)["n"] == 5, str(_pv25))
_ls25 = _sz.listing(_it25, "fresh")
check("sztab: the car's folder lists every item in reading order, n from 1",
      _ls25["count"] == 5 and [r["n"] for r in _ls25["items"]] == [1, 2, 3, 4, 5]
      and _ls25["items"][2] == {"n": 3, "id": "CQ-1", "kind": "cq", "title": "Krzywa gotówki"}
      and _ls25["items"][1]["title"] == "Czy liczyć osobno?", str(_ls25))
# the car's rows say where an item belongs and what it asks, without "Zalecam:" (Kamil 2026-12-11)
_e25 = [_sz.etykieta(x) for x in _sz.items({"cqPytania": [
    {"id": "CQ-9", "naglowek": "Zalecam: odpisz „zamknij” — gotowe", "zakladka": "Umowy",
     "tekst": "ZOHO SIGN / korekta (FB-6fe315f9) — wariant A wymaga testu"},
    {"id": "CQ-8", "naglowek": "Zalecam: tak", "zakladka": "",
     "tekst": "Długie zdanie bez tematu na początku. Potem — coś jeszcze"}]})]
check("sztab rows: tab · topic first, then the ask without 'Zalecam:'",
      _e25 == ["Umowy · Zoho Sign / korekta: Odpisz „zamknij” — gotowe", "Tak"], str(_e25))
_d25 = _tf.mkdtemp(prefix="czytaj-selftest-25-")
_env25, _f25 = os.environ.get("CZYTAJ_SZTAB_CACHE"), _sz._fetch
os.environ["CZYTAJ_SZTAB_CACHE"] = os.path.join(_d25, "sztab.json")
_n25 = []
def _ok25():
    _n25.append(1); return {"raport": {"data": "d%d" % len(_n25)}}
def _bad25():
    _n25.append(1); raise RuntimeError("offline")
try:
    _sz._fetch = _ok25
    _l1 = _sz.load()
    _l2 = _sz.load()
    _l3 = _sz.load(now=time.time() + _sz.SZTAB_TTL_S + 1)
    _sz._fetch = _bad25
    _l4 = _sz.load(refresh=True)
    os.unlink(os.environ["CZYTAJ_SZTAB_CACHE"])
    _l5 = _sz.load()
finally:
    _sz._fetch = _f25
    if _env25 is None:
        os.environ.pop("CZYTAJ_SZTAB_CACHE", None)
    else:
        os.environ["CZYTAJ_SZTAB_CACHE"] = _env25
    _sh.rmtree(_d25, ignore_errors=True)
check("sztab: one fetch per TTL, a failed fetch reads the last good copy, nothing at all = empty",
      [x[1] for x in (_l1, _l2, _l3, _l4, _l5)] == ["fresh", "cached", "fresh", "stale", "none"]
      and _l4[0]["raport"]["data"] == "d2" and _l5[0] == {} and len(_n25) == 4,
      str([(x[1], x[0]) for x in (_l1, _l2, _l3, _l4, _l5)]))
_calls25 = []
_o25w = (vw._sztab_items, vw._kb_stream_start, vw._czytaj_audio_playing, dict(vw._sztab), dict(vw._kbs))
vw._sztab_items = lambda refresh=False, src="sztab": _it25
vw._czytaj_audio_playing = lambda: False
def _start25(n, wait_new, target=None):
    _calls25.append((n, target(n)[0][:12])); return 77
vw._kb_stream_start = _start25
try:
    vw._sztab["n"] = 0
    _r25 = [vw._press_sztab("up"), vw._press_sztab("up"), vw._press_sztab("fwd"), vw._press_sztab("at", 3),
            vw._press_sztab("up"), vw._press_sztab("at", 50)]
    _down25 = vw._press_sztab("down")
    vw._sztab_items = lambda refresh=False, src="sztab": []
    _empty25 = vw._press_sztab("up")
finally:
    (vw._sztab_items, vw._kb_stream_start, vw._czytaj_audio_playing, _s25, _k25) = _o25w
    vw._sztab.clear(); vw._sztab.update(_s25); vw._kbs.clear(); vw._kbs.update(_k25)
check("sztab press: Vol+ next, previous back, at = that item, past the end = the last; Vol− and an empty list = 204",
      [n for n, _ in _calls25] == [1, 2, 1, 3, 4, 5]
      and all(r[0] == 202 and json.loads(r[1])["stream"] == 77 for r in _r25)
      and json.loads(_r25[3][1])["preview"]["n"] == 3 and _calls25[2][1] == "Raport poran"
      and _down25[0] == 204 and _empty25[0] == 204, f"{_calls25} {[r[0] for r in _r25]}")

# 25b. Source "Trener" (Kamil 2026-12-12): the MaratonKiller coach's answers, newest first --------------
import trener as _tr
_lst25b = _tr.items([("11.12 17:42", {"Pytanie": "Raport po **biegu**. Czy jutro?", "Odpowiedź": "Jutro *lekko*."},
                      "Szczegóły: tętno."),
                     ("09.12 21:51", {"Pytanie": "", "Odpowiedź": "Zmieniłem dzień."}, ""),
                     ("08.12 20:00", {"Pytanie": "x", "Odpowiedź": ""}, "")])
_li25b = _tr.listing(_lst25b, "fresh")
check("trener: an item per answer, newest first; reads when, the question's start, the answer and the rest",
      len(_lst25b) == 2 and _li25b["count"] == 2 and _li25b["items"][0]["title"].startswith("11.12 17:42 · Raport po biegu")
      and "Jutro lekko." in _lst25b[0]["speak"] and "W całości. Szczegóły: tętno." in _lst25b[0]["speak"]
      and "*" not in _lst25b[0]["speak"] and _tr.preview(_lst25b, 2)["text"].startswith("09.12 21:51 · Zmieniłem")
      and _tr.preview(_lst25b, 1)["src"] == "trener", repr(_lst25b[0]["speak"][:120]))
_d25b, _s25b = _tr.load()
check("trener: the live MaratonKiller notes load (or say none)", _s25b in ("fresh", "none")
      and (_s25b == "none" or isinstance(_d25b, list)), _s25b)
_o25c = vw._sztab_items
vw._sztab_items = lambda refresh=False, src="sztab": _lst25b if src == "trener" else []
_ok25c = vw._kb_stream_start
vw._kb_stream_start = lambda n, wait_new, target=None: 78
_oa25c = vw._czytaj_audio_playing
vw._czytaj_audio_playing = lambda: False
try:
    _r25c = vw._press_sztab("at", 1, "trener")
    _e25c = vw._press_sztab("at", 1, "sztab")
finally:
    vw._sztab_items, vw._kb_stream_start, vw._czytaj_audio_playing = _o25c, _ok25c, _oa25c
    vw._lists["trener"]["n"] = 0
check("trener press: its own list and position, Sztab untouched",
      _r25c[0] == 202 and json.loads(_r25c[1])["preview"]["src"] == "trener" and _e25c[0] == 204,
      f"{_r25c[0]} {_e25c[0]}")

# 25c. Source "Messenger" (Kamil 2026-12-12): conversations from the keyboard's notification listener --
import messenger as _ms
_d25m = _tf.mkdtemp(prefix="czytaj-selftest-messenger-")
_env25m = os.environ.get("CZYTAJ_MESSENGER_STORE")
os.environ["CZYTAJ_MESSENGER_STORE"] = os.path.join(_d25m, "m.json")
try:
    _k25m = _ms.save(json.dumps({"seen": {"com.facebook.orca": 1765540860000, "x; rm": 1}, "conversations": [
        {"key": "c1", "title": "Ania", "messages": [{"who": "Ania", "text": "Hej", "at": 1765540800000},
                                                     {"who": "Ania", "text": "Będziesz o 17?", "at": 1765540860000}]},
        {"key": "c2", "title": "Grupa", "messages": [{"who": "Tomek", "text": "  "}]},
        {"title": "bez klucza", "messages": [{"who": "x", "text": "y"}]}]}).encode())
    _l25m = _ms.items(_ms.load()[0])
    _st25m = _ms.status()
    _sp25m = _ms._spoken("Wypełnijcie: https://leszek155-20155.mikrus.cloud/form/x 4-5 różnymi...")
finally:
    if _env25m is None:
        os.environ.pop("CZYTAJ_MESSENGER_STORE", None)
    else:
        os.environ["CZYTAJ_MESSENGER_STORE"] = _env25m
    _sh.rmtree(_d25m, ignore_errors=True)
check("messenger: a snapshot keeps conversations with text and a key; an item says who wrote what",
      _k25m == 1 and len(_l25m) == 1 and _l25m[0]["id"] == "c1" and _l25m[0]["speak"].count("Ania,") == 1
      and _l25m[0]["speak"].endswith("Będziesz o 17?") and _l25m[0]["title"].startswith("Ania · ")
      and _ms.listing(_l25m)["src"] == "messenger" and _st25m["seen"] == {"com.facebook.orca": 1765540860000}
      and _sp25m == "Wypełnijcie: link do strony leszek155-20155.mikrus.cloud 4-5 różnymi. Dalszy ciąg tylko w Messengerze.",
      repr(_l25m[:1]))

# 26. Source "Okna" (Kamil 2026-12-11): the car lists the open Claude Code windows -----------------
import okna as _okna
_H26 = "/data/data/com.termux/files/home"
_out26 = "\n".join([
    "0\t100\tauto-wznow\t@1\t1\t1\t" + _H26,                        # detached: not his
    "1\t300\tclaude\t@20\t3\t1\t" + _H26 + "/projekty/UtilityHub",
    "1\t300\tclaude\t@2\t1\t0\t" + _H26 + "/projekty/Dzienne-petle",
    "1\t200\tstary\t@9\t1\t1\t" + _H26 + "/projekty/X",             # attached but older
    "garbage"])
_w26 = _okna.parse(_out26, _H26)
check("okna: only the session shown in Termux, in tmux order, PRoot paths, names = projects",
      [(w["id"], w["name"], w["path"], w["active"]) for w in _w26]
      == [("@2", "Dzienne-petle", "/root/projekty/Dzienne-petle", False),
          ("@20", "UtilityHub", "/root/projekty/UtilityHub", True)], repr(_w26))
_l26 = _okna.listing(_w26, {"@20": {"head": "Gotowe. " + "słowo " * 40, "writing": True}})
check("okna listing: on screen / writing + the reply's head, shortened; none = 'brak odpowiedzi'",
      _l26["count"] == 2 and _l26["items"][0]["subtitle"] == "brak odpowiedzi"
      and _l26["items"][1]["subtitle"].startswith("na ekranie · Claude pisze — Gotowe. słowo")
      and _l26["items"][1]["subtitle"].endswith("\u2026") and _l26["items"][1]["title"] == "UtilityHub",
      repr(_l26))
_l26b = _okna.listing(_w26[:1], {"@2": {"head": "Ok.", "time": "14:32"}})
check("okna listing: the last reply's time leads the subtitle",
      _l26b["items"][0]["subtitle"] == "14:32 — Ok.", repr(_l26b))
import tempfile as _tf26
_d26 = _tf26.mkdtemp()
_t26 = os.path.join(_d26, "t.jsonl")
with open(_t26, "w") as _f26:
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T08:05:00Z",
                           "message": {"content": [{"type": "text", "text": "Gotowe."}]}}) + "\n")
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T09:00:00Z",
                           "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"text": "x"}}]}}) + "\n")
    _f26.write(json.dumps({"type": "user", "timestamp": "2026-12-11T09:01:00Z",
                           "message": {"content": [{"type": "text", "text": "assistant"}]}}) + "\n")
import datetime as _dt26
_want26 = _dt26.datetime(2026, 12, 11, 8, 5, tzinfo=_dt26.timezone.utc).astimezone().strftime("%H:%M")
check("okna: the last reply time = the newest assistant TEXT entry, in local time",
      _okna.last_reply_time(_t26) == _want26 and _okna.last_reply_time(_t26 + ".none") == "",
      _okna.last_reply_time(_t26))
# 2026-12-13: the car marks a window Kamil already answered (his prompt after the newest reply)
check("okna: the user entry after the reply above is not Kamil's prompt? it is — answered",
      _okna.last_reply(_t26) == (_want26, True), _okna.last_reply(_t26))
_t26b = os.path.join(_d26, "t2.jsonl")
with open(_t26b, "w") as _f26:
    _f26.write(json.dumps({"type": "user", "timestamp": "2026-12-11T07:00:00Z", "message": {"content": "Zrób to."}}) + "\n")
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T08:05:00Z",
                           "message": {"content": [{"type": "text", "text": "Gotowe."}]}}) + "\n")
    for _u in ({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
               {"type": "user", "isMeta": True, "message": {"content": "hook note"}},
               {"type": "user", "message": {"content": "<command-name>/artifacts</command-name>"}},
               {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}):
        _f26.write(json.dumps(_u) + "\n")
check("okna: tool results, hook notes, slash commands and interrupts are not an answer",
      _okna.last_reply(_t26b) == (_want26, False), _okna.last_reply(_t26b))
_t26c = os.path.join(_d26, "t3.jsonl")
with open(_t26c, "w") as _f26:
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T08:05:00Z",
                           "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Gotowe."}]}}) + "\n")
    _f26.write(json.dumps({"type": "user", "message": {"content": "Dodaj jeszcze to."}}) + "\n")
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T08:10:00Z",
                           "message": {"stop_reason": "tool_use", "content": [{"type": "text", "text": "Kamil: robię to, " + "x" * 300}]}}) + "\n")
_want26c = _dt26.datetime(2026, 12, 11, 8, 10, tzinfo=_dt26.timezone.utc).astimezone().strftime("%H:%M")
check("okna: a message mid-turn while Claude works on his answer keeps 'answered'",
      _okna.last_reply(_t26c) == (_want26c, True), _okna.last_reply(_t26c))
with open(_t26c, "a") as _f26:
    _f26.write(json.dumps({"type": "assistant", "timestamp": "2026-12-11T08:20:00Z",
                           "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Zrobione."}]}}) + "\n")
check("okna: the turn's final reply clears 'answered'", _okna.last_reply(_t26c)[1] is False, _okna.last_reply(_t26c))
_l26c = _okna.listing(_w26[:1], {_w26[0]["id"]: {"head": "Ok.", "time": "14:32", "answered": True}})
check("okna listing tags an answered window", "odpowiedziałeś" in _l26c["items"][0]["subtitle"], _l26c)
_n26 = [{"id": "@1", "active": False}, {"id": "@4", "active": True}, {"id": "@7", "active": False}]
check("okna next window wraps around and goes back", _okna.next_id(_n26) == "@7"
      and _okna.next_id(_n26[:2]) == "@1" and _okna.next_id(_n26, -1) == "@1" and _okna.next_id([]) == "",
      _okna.next_id(_n26))
check("okna select refuses anything but a tmux window id", not _okna.select("claude:1; rm") and not _okna.select(""))
# 2026-12-13: /artifacts left open in a window ate the car dictation → close panels before typing
_p27 = ("  ❯ ⧉ Karpacz — render Blender         index.html · private · 49m ago\n    ↓ 86 more\n"
        "  x to dismiss · c to copy url · d to delete · p to pin · / to search\n"
        "  · r to refresh · Enter to open · Ctrl+R to rename · Esc to close\n")
_q27 = "  ❯ 1. Tak\n    2. Nie\n\n  Enter to select · ↑/↓ to navigate · Esc to cancel\n"
_i27 = ("✻ Brewing… (12s · esc to interrupt)\n────\n❯ \n────\n  66% │ O5.5/1M │ HIGH │ KmylTation\n"
        "  ⏵⏵ bypass permissions on · 1 shell · ⧉ index · ↓ to manage\n")
check("okna sees a Claude Code panel or question over the input box, not a working/idle prompt",
      _okna.panel_open(_p27) and _okna.panel_open(_q27) and not _okna.panel_open(_i27) and not _okna.panel_open(""),
      (_okna.panel_open(_p27), _okna.panel_open(_q27), _okna.panel_open(_i27)))
# 2026-12-13: "pracuje" missing while a session handed over / loaded (transcript still) → the screen says it
_b27 = ("     … +13 lines (3s)\n● Infusing… (3m 1s · ↓ 3.3k tokens)\n────\n❯ \n────\n  20% │ O5.5/1M │ HIGH │ KmylTation\n"
        "  ⏵⏵ bypass permissions on · 2 shells · esc to interrupt · ↓ to mana…\n")
_d27 = ("✻ Brewed for 2m 28s · done 12:24 PM · 1 shell still running\n────\n❯ \n────\n"
        "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage\n")
check("okna sees Claude working on a window's screen (spinner or 'esc to interrupt'), not when done",
      _okna.screen_busy(_b27) and _okna.screen_busy("● Infusing… (12s)\n") and not _okna.screen_busy(_d27)
      and not _okna.screen_busy(""), (_okna.screen_busy(_b27), _okna.screen_busy(_d27)))
_saved27 = (_okna.tmux, dict(_okna._last))
_okna._last.update(t=0.0, v=[{"id": "@2"}, {"id": "@4"}])
_seen27 = []
def _fake_tmux27(*a, **k):
    _seen27.append(a)
    return 0, (_out26 + _okna._PANE_MARK + "@2\n" + _b27 + _okna._PANE_MARK + "@4\n" + _d27)
_okna.tmux = _fake_tmux27
try:
    _w27, _busy27 = _okna.windows_busy()
finally:
    _okna.tmux = _saved27[0]; _okna._last.clear(); _okna._last.update(_saved27[1])
check("okna lists windows and their screens in ONE tmux call",
      len(_seen27) == 1 and _busy27 == {"@2": True, "@4": False} and [w["id"] for w in _w27] == [w["id"] for w in _w26],
      (len(_seen27), _busy27))
_i27b = _okna.window_info([{"id": "@9", "path": "/nonexistent-czytaj-test"}], {"@9": True})
check("okna: a busy screen makes the window 'Claude pisze' even with no transcript", _i27b["@9"].get("writing") is True, _i27b)

# 28: a question open (AskUserQuestion, Kamil 2026-12-15) is "czeka na Ciebie", not "Claude pisze"
import json as _j28, tempfile as _tf28, os as _os28
_d28 = _tf28.mkdtemp(prefix="czytaj-ask-")
def _tr28(name, entries):
    p = _os28.path.join(_d28, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write("\n".join(_j28.dumps(e) for e in entries) + "\n")
    return p
_ask28 = {"type": "assistant", "timestamp": "2026-12-15T12:20:00Z", "message": {"stop_reason": "tool_use", "content": [
    {"type": "tool_use", "name": "AskUserQuestion", "input": {"questions": [{"question": "Który dźwięk?"}]}}]}}
_p28a = _tr28("asking.jsonl", [{"type": "user", "message": {"content": "zrób ton"}}, _ask28,
                               {"type": "system", "content": "hook"}])
_p28b = _tr28("answered.jsonl", [_ask28, {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Krótki ton"}]}}])
_p28c = _tr28("other.jsonl", [{"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
    {"type": "tool_use", "name": "Bash", "input": {}}]}}])
from _speak import claude_asking as _ca28
_r28 = _ca28(_p28a)
check("czytaj sees an open question (AskUserQuestion) and its text; answered or another tool is not one",
      _r28 is not None and _r28["question"] == "Który dźwięk?" and _ca28(_p28b) is None and _ca28(_p28c) is None,
      (_r28, _ca28(_p28b), _ca28(_p28c)))
_l28 = _okna.listing([{"id": "@3", "name": "UtilityHub", "active": True}],
                     {"@3": {"head": "Który dźwięk?", "time": "13:20", "asking": True, "writing": False, "answered": True}})
_s28 = _l28["items"][0]["subtitle"]
check("okna tags an open question 'czeka na Ciebie' — not 'Claude pisze', not 'odpowiedziałeś'",
      "czeka na Ciebie" in _s28 and "Claude pisze" not in _s28 and "odpowiedziałeś" not in _s28
      and _s28.startswith("13:20") and _s28.endswith("Który dźwięk?"), _s28)
check("okna: an ISO time → local HH:MM, junk → ''", len(_okna._hhmm("2026-12-15T12:20:00Z")) == 5 and _okna._hhmm("x") == "",
      _okna._hhmm("2026-12-15T12:20:00Z"))

# 29: the weekly limit in words for the panel / car (limit.py, Kamil 2026-12-15)
import limit as _lim29
_c29 = {"seven_day": {"used_pct": 56, "resets_at_epoch": 1000 + 47 * 3600 + 25 * 60}, "fetched_at_epoch": 900,
        "pace": {"used_hwm": 57.0, "projection_pct": 79.4, "status": "LOW"},
        "model_scoped": [{"display_name": "Fable", "used_pct": 10, "used_hwm": 10.0, "projection_pct": 13.9, "status": "LOW"}]}
_r29 = _lim29.summary(_c29, now=1000)
check("limit: 7d used (HWM) → projection, reset in words, the model bucket",
      _r29["title"] == "Limit tygodnia 57% → 79%" and _r29["sub"] == "reset za 1 d 23 h · Fable 10% → 14%"
      and _r29["status"] == "LOW" and not _r29["old"], _r29)
_o29 = _lim29.summary(_c29, now=900 + 3 * 3600)
_x29 = _lim29.summary(_c29, now=1000 + 48 * 3600)
check("limit: old data says its age; a week rolled over drops the projection",
      "dane sprzed 3 h" in _o29["sub"] and _x29["arrow"] == "→ ?" and "nowy tydzień" in _x29["sub"], (_o29, _x29))
_n29 = _lim29.summary(None, now=1000)
_f29 = _lim29.summary({"seven_day": {"used_pct": 100}, "pace": {"status": "OK"}, "extra_usage": {"is_enabled": True}}, now=1)
check("limit: no cache → 'brak danych'; 100% → spill-over mark, no projection",
      not _n29["ok"] and "brak danych" in _n29["title"] and _f29["short"] == "100% ⚡ extra" and _f29["status"] == "OVER"
      and _f29["sub"] == "",
      (_n29, _f29))
check("limit: a missing / broken file does not throw", _lim29.read("/nonexistent/x.json")["ok"] is False)

# 30: an idle session compacted on its own ("Compacted while idle", Kamil 2026-12-15) is not working and
# not answered — the compaction summary is written as a user entry
_rep30 = {"type": "assistant", "timestamp": "2026-12-15T18:32:00Z", "message": {"stop_reason": "end_turn",
          "content": [{"type": "text", "text": "Poprawka budowania jest w gicie, wypchnięta."}]}}
_cmp30 = [{"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
          {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
           "message": {"content": "This session is being continued from a previous conversation."}},
          {"type": "system", "subtype": "informational", "content": "Compacted while idle"},
          {"type": "mode", "mode": "normal"}]
_p30 = _tr28("idle-compact.jsonl", [{"type": "user", "message": {"content": "zbuduj"}}, _rep30] + _cmp30)
_p30w = _tr28("midturn-compact.jsonl", [{"type": "user", "message": {"content": "zbuduj"}},
    {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}]
    + _cmp30[:2])
_lr30 = _okna.last_reply(_p30)
check("idle compaction: not 'Claude pisze', not 'odpowiedziałeś', the reply's time stays; mid-turn still works",
      not _sp22.claude_writing(_p30) and _lr30[1] is False and len(_lr30[0]) == 5 and _sp22.claude_writing(_p30w)
      and _ca28(_p30) is None and _sp22.turn_has_text(_p30),
      (_sp22.claude_writing(_p30), _lr30, _sp22.claude_writing(_p30w), _sp22.turn_has_text(_p30)))

# 31: Nagraj with Trener picked asks the coach (Kamil 2026-12-16) — through MaratonKiller's own
# "Zapytaj trenera" (POST /trener/teraz, a 303 back with msg / err), busy → its queue, down → the file
import http.server as _hs31, threading as _th31, urllib.parse as _up31
_got31 = []
_mode31 = {"m": "ok"}
class _H31(_hs31.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        q = _up31.parse_qs(self.rfile.read(n).decode())["q"][0]
        _got31.append((self.path, q))
        m = _mode31["m"]
        if self.path == "/trener/teraz" and m == "busy":
            loc = "/trener?msg=" + _up31.quote("Trener już pracuje — odśwież za chwilę")
        elif self.path == "/trener/teraz" and m == "nomodel":
            loc = "/trener?err=" + _up31.quote("serwer nie widzi polecenia `claude` — trener odpowie o 21:00")
        elif self.path == "/trener/pytanie":
            loc = "/trener?msg=" + _up31.quote("Pytanie zapisane — trener odpowie dziś o 21:00")
        else:
            loc = "/trener?msg=" + _up31.quote("Trener myśli — odpowiedź pojawi się tutaj za kilka minut")
        self.send_response(303); self.send_header("Location", loc); self.send_header("Content-Length", "0"); self.end_headers()
_srv31 = _hs31.HTTPServer(("127.0.0.1", 0), _H31)
_th31.Thread(target=_srv31.serve_forever, daemon=True).start()
_p31 = _srv31.server_address[1]
_a31 = _tr.ask("  Raport po biegu:\n10 km, łydka OK  ", port=_p31)
_mode31["m"] = "busy"; _b31 = _tr.ask("drugie", port=_p31)
_mode31["m"] = "nomodel"; _c31 = _tr.ask("trzecie", port=_p31)
_srv31.shutdown(); _srv31.server_close()
_file31 = []
_d31 = _tr.ask("czwarte", port=_p31, timeout=2, queue=_file31.append)
check("trener.ask: sent like the app's button; busy → its queue; no model → saved, says when; down → the file",
      _a31["ok"] and _a31["how"] == "teraz" and _got31[0] == ("/trener/teraz", "Raport po biegu: 10 km, łydka OK")
      and _b31["ok"] and _b31["how"] == "kolejka" and _got31[1:3] == [("/trener/teraz", "drugie"), ("/trener/pytanie", "drugie")]
      and _c31["ok"] and "21:00" in _c31["msg"] and _d31["ok"] and _d31["how"] == "plik" and _file31 == ["czwarte"]
      and not _tr.ask("   ", port=_p31)["ok"],
      (_a31, _b31, _c31, _d31, _got31, _file31))

# 32. Not heard yet (Kamil 2026-12-18): a pick reads every message since his prompt not picked before --
import tempfile as _tf32
_t32 = os.path.join(_tf32.mkdtemp(), "t.jsonl")
def _a32(text, stop="end_turn"):
    return json.dumps({"type": "assistant", "timestamp": "2026-12-18T09:00:00Z",
                       "message": {"stop_reason": stop, "content": [{"type": "text", "text": text}]}}) + "\n"
with open(_t32, "w") as _f32:
    _f32.write(_a32("Stara odpowiedź."))
    _f32.write(json.dumps({"type": "user", "timestamp": "2026-12-18T09:01:00Z",
                           "message": {"content": [{"type": "text", "text": "Zrób to."}]}}) + "\n")
    _f32.write(_a32("Krótka notka.", "tool_use"))
    _f32.write(_a32("Pierwsza."))
    _f32.write(_a32("Druga."))
    _f32.write(_a32("Trzecia"))
check("okna: replies since his last prompt (notes between tool calls left out)",
      _okna.replies_since_prompt(_t32) == 3, _okna.replies_since_prompt(_t32))
check("okna: unheard = since his prompt, minus what a pick read; capped",
      _okna.unheard_count(3, 10, None) == 3 and _okna.unheard_count(3, 10, 9) == 1
      and _okna.unheard_count(3, 10, 10) == 0 and _okna.unheard_count(9, 20, None) == _okna.UNHEARD_MAX
      and _okna.unheard_count(0, 10, None) == 0)
_s32 = _okna.several_text(["Pierwsza.", "**Druga**", "Trzecia"])
check("okna: several messages read as one, oldest first, counted",
      _s32 == "Trzy nowe wiadomości. Pierwsza. Kolejna. Druga. Kolejna. Trzecia."
      and _okna.several_text(["Jedna."]) == "Jedna.", _s32)

# 33. The panel's reader (Kamil 2026-12-20): a whole message by number, clamped, none = n 0 ----------
_m33 = [_okna.message(["A **raz**.", "B.", "C."], k) for k in (1, 3, 9, 0)]
check("okna: message n back, whole and raw; clamped to 1..count",
      [(m["n"], m["text"]) for m in _m33] == [(1, "C."), (3, "A **raz**."), (3, "A **raz**."), (1, "C.")]
      and all(m["count"] == 3 for m in _m33) and _okna.message([], 2) == {"n": 0, "count": 0, "text": ""},
      repr(_m33))

# 34. A voice per window (Kamil 2026-12-20): Wilga's own voices, one per project, kept ----------------
import czytaj_paths as _cz34
import piper_server as _ps34
import tempfile as _tf34
check("voices: project from the transcript's dir; a bare non-transcript name is none",
      _cz34.project_of("/root/.claude/projects/-root-projekty-UtilityHub/ab.jsonl") == "UtilityHub"
      and _cz34.project_of("/x/-root/ab.jsonl") == "root" and _cz34.project_of("sztab") == ""
      and _cz34.project_of("") == "", _cz34.project_of("/x/-root/ab.jsonl"))
_a34 = {}
for _p34 in ("A", "B", "C"):
    _a34[_p34] = _cz34.pick_window_voice(_a34, "tomasz")
check("voices: the chosen voice first, then free ones; all taken → round again",
      _a34 == {"A": "tomasz", "B": "marta", "C": "kuba"}
      and _cz34.pick_window_voice({str(i): v for i, v in enumerate(_cz34.WINDOW_VOICE_ORDER)}, "tomasz") == "tomasz",
      repr(_a34))
_f34 = os.path.join(_tf34.mkdtemp(), "v.json")
_orig34 = _cz34.load_settings
_cz34.load_settings = lambda: {**_orig34(), "voice": "pl_PL-wilga_tomasz"}
_v34 = [_cz34.window_voice(t, _f34) for t in ("/p/-root-projekty-A/1.jsonl", "/p/-root-projekty-B/2.jsonl",
                                               "/p/-root-projekty-A/3.jsonl", "")]
_cz34.load_settings = lambda: {**_orig34(), "voice": "pl_PL-gosia-medium"}
_off34 = _cz34.window_voice("/p/-root-projekty-A/1.jsonl", _f34)
_cz34.load_settings = _orig34
check("voices: a window keeps its voice (saved), no window = chosen; a piper voice chosen = off",
      _v34 == ["pl_PL-wilga_tomasz", "pl_PL-wilga_marta", "pl_PL-wilga_tomasz", ""] and _off34 == ""
      and json.load(open(_f34)) == {"A": "tomasz", "B": "marta"}, repr((_v34, _off34)))
_d34 = _ps34.DEFAULT_VOICE
_ps34.DEFAULT_VOICE = "pl_PL-wilga_tomasz"
_l34 = [_ps34.daemon_path_line("/t/x.raw", v) for v in ("pl_PL-wilga_kuba", "pl_PL-wilga_tomasz", "", "pl_PL-gosia-medium")]
_ps34.DEFAULT_VOICE = "pl_PL-gosia-medium"
_l34b = _ps34.daemon_path_line("/t/x.raw", "pl_PL-wilga_kuba")
_ps34.DEFAULT_VOICE = _d34
check("voices: the daemon line carries another Wilga voice; same / none / piper = the path alone",
      _l34 == ["/t/x.raw\tkuba\n", "/t/x.raw\n", "/t/x.raw\n", "/t/x.raw\n"] and _l34b == "/t/x.raw\n", repr(_l34))
_c34 = [_cz34.change_window_voice("A", "kuba", _f34), _cz34.change_window_voice("B", "kuba", _f34),
        _cz34.change_window_voice("Z", "zosia", _f34), _cz34.change_window_voice("A", "gosia", _f34),
        _cz34.change_window_voice("B", "pl_PL-wilga_tomasz", _f34)]
check("voices: Zmień gives a registered window a free voice; taken / unknown window / non-Wilga refused, a freed one is free",
      _c34 == [True, False, False, False, True] and _cz34.window_voices(_f34) == {"A": "kuba", "B": "tomasz"},
      repr((_c34, _cz34.window_voices(_f34))))

print()
if FAILS:
    print(f"SELFTEST FAILED: {len(FAILS)} check(s) — {', '.join(FAILS)}")
    sys.exit(1)
print("SELFTEST PASSED — all green")
sys.exit(0)
