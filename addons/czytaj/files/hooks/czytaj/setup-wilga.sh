#!/usr/bin/env bash
# Wilga TTS for czytaj (2026-12-05): venv + model next to the piper voices. Idempotent.
# After it, the keyboard's Czytanie tab lists "Wilga Dorota … Wilga Jerzy" (czytaj_paths.available_voices).
# Run from PRoot Ubuntu (the venv uses its python3; czytaj's synth server runs there too).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PIPER_HOME="$(python3 -c "import sys; sys.path.insert(0, '$HERE'); import czytaj_paths as c; print(c.PIPER_HOME)")"
W="$PIPER_HOME/wilga"
VERSION="${WILGA_VERSION:-0.3.0}"
mkdir -p "$W/pl"
[ -x "$W/venv/bin/python" ] || python3 -m venv "$W/venv"
"$W/venv/bin/pip" install -q "wilga==$VERSION" huggingface_hub
if [ ! -f "$W/pl/model.onnx" ]; then
  "$W/venv/bin/python" - "$W/pl" <<'EOF'
import shutil, sys
from huggingface_hub import hf_hub_download
for name in ("model.onnx", "config.json"):
    shutil.copy(hf_hub_download("lion-ai/wilga", f"pl/{name}"), f"{sys.argv[1]}/{name}")
EOF
fi
"$W/venv/bin/python" -c "import wilga; t = wilga.Wilga('pl', model_dir='$W/pl', threads=4); t.speak('Test.'); print('wilga', wilga.__version__, 'OK:', ', '.join(t.voices))" 2>/dev/null
echo "Gotowe. Głos wybierz w klawiaturze: Ustawienia → Czytanie."
