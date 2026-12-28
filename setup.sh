#!/usr/bin/env bash
# One-time setup for VoiceType.
#  1. installs Python packages (faster-whisper, pyaudio)
#  2. lets the logged-in desktop user create a virtual keyboard (/dev/uinput) -- needs sudo once
#  3. adds the Ctrl+Alt+Space hotkey and starts VoiceType on login
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "==> Python packages"
python3 -c "import faster_whisper" 2>/dev/null || pip install --user faster-whisper
python3 -c "import torch" 2>/dev/null && ! python3 -c "import whisper" 2>/dev/null && pip install --user --no-deps openai-whisper && pip install --user more-itertools tqdm
python3 -c "import pyaudio" 2>/dev/null || pip install --user pyaudio || echo "   (if that failed: sudo apt install python3-pyaudio)"

echo "==> Virtual keyboard permission (/dev/uinput)"
RULE=/etc/udev/rules.d/60-voicetype-uinput.rules
if [ -w /dev/uinput ]; then
  echo "   already writable, nothing to do"
else
  echo "   Installing $RULE (gives the active desktop user access to /dev/uinput)"
  echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' | sudo tee "$RULE" >/dev/null
  sudo modprobe uinput || true
  sudo udevadm control --reload-rules
  sudo udevadm trigger --name-match=uinput
  sleep 1
  if [ -w /dev/uinput ]; then echo "   OK"; else echo "   Not writable yet -- log out and back in, then it will be."; fi
fi

echo "==> Hotkey + autostart"
python3 "$DIR/voicetype.py" install "$@"

echo
echo "Done. Start it now with:  python3 $DIR/voicetype.py &"
echo "Then press Ctrl+Alt+Space in any app, speak, and pause."
