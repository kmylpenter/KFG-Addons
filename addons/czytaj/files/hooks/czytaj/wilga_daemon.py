#!/usr/bin/env python3
"""Wilga TTS (lion-ai/wilga, 24 kHz, ONNX on CPU) behind the piper-daemon protocol (2026-12-05).

Runs under the Wilga venv's python (czytaj_paths.WILGA_PYTHON), never the system one: only that venv
has onnxruntime + wilga. czytaj picks it instead of piper-daemon when the voice is pl_PL-wilga_<name>.

Daemon (piper_server._spawn_daemon):  wilga_daemon.py --voice marta --speed 1.6667 --model-dir DIR
    prints READY, then per request reads two lines — the output path (optionally "PATH\tVOICE": that
    request in another of the model's voices, 2026-12-20: a voice per window), the text — writes raw float32
    little-endian mono PCM at 24 kHz to the path and answers OK (or ERR). EOF on stdin = exit.
One shot (piper_stream.synthesize_one_shot, the cold fallback):  ... --once OUT_PATH  < text

Text with nothing to pronounce (only symbols) gets a short silence, not ERR: two ERRs in a row make
piper_server recycle the warm daemon, and a lone "—" chunk must not cost a cold restart.
Only stdlib + wilga/numpy; no czytaj imports (different interpreter).
"""
import argparse
import os
import sys

THREADS = 4   # explicit: without it onnxruntime pins threads to cores and PRoot refuses (pthread_setaffinity_np)


def _load(model_dir: str):
    os.environ.setdefault("HF_HUB_OFFLINE", "1")   # local model only, never a download mid-read
    import wilga
    return wilga, wilga.Wilga("pl", model_dir=model_dir, threads=THREADS)


def _synth(wilga, tts, text: str, voice: str, speed: float) -> bytes:
    import numpy as np
    try:
        audio = tts.speak(text, voice=voice, speed=speed)
    except wilga.NothingToPronounce:
        audio = np.zeros(int(wilga.SAMPLE_RATE * 0.1), dtype=np.float32)
    return np.asarray(audio, dtype="<f4").tobytes()


def _write(path: str, data: bytes) -> None:
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)   # the reader checks the path exists → never see half a file


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="marta")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--once", default="")
    a = ap.parse_args()
    wilga, tts = _load(a.model_dir)
    if a.voice not in tts.voices:
        print(f"wilga_daemon: unknown voice {a.voice!r}, have {tts.voices}", file=sys.stderr)
        return 2
    if a.once:
        text = sys.stdin.buffer.read().decode("utf-8", "replace").replace("\n", " ").strip()
        _write(a.once, _synth(wilga, tts, text, a.voice, a.speed))
        return 0
    out = sys.stdout
    out.write("READY\n")
    out.flush()
    stdin = sys.stdin.buffer
    while True:
        path = stdin.readline()
        text = stdin.readline()
        if not path or not text:
            return 0
        path, _, voice = path.decode("utf-8", "replace").strip().partition("\t")
        voice = voice.strip() if voice.strip() in tts.voices else a.voice
        try:
            _write(path, _synth(wilga, tts, text.decode("utf-8", "replace").strip(), voice, a.speed))
            out.write("OK\n")
        except Exception as e:  # noqa: BLE001 — one bad request answers ERR, the daemon stays warm
            print(f"wilga_daemon: {e!r}", file=sys.stderr)
            out.write("ERR\n")
        out.flush()


if __name__ == "__main__":
    sys.exit(main())
