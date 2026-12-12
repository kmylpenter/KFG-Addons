#!/usr/bin/env python3
"""A message to Kamil in the middle of a turn, through a tool call (Kamil 2026-12-12).

Text written between tool calls sometimes never reaches the Claude Code transcript (checked 2026-12-12:
the answers written right after a hook's or Kamil's mid-turn message had only thinking + tool_use
recorded — no text block), and czytaj reads the transcript, so he never heard them. A tool call is
always recorded. Usage (Bash):

    python3 ~/.claude/hooks/czytaj/do_kamila.py <<'EOF'
    Kamil: …the message…
    EOF

It prints the message (so it shows on screen), and `_speak._turn_texts` puts it in the reply queue
(previous / next, the car's list) from the tool call itself; with /czytaj on here it is read at once.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    text = (sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()).strip()
    if not text:
        return 0
    print(text)
    try:
        from _speak import is_active, is_recording, is_in_call, speak_text_now
        if is_active(os.getcwd()) and not is_recording() and not is_in_call():
            speak_text_now(text, owner="do-kamila", priority="active")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
