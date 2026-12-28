# VoiceType: offline dictation into any app

Press a hotkey and start talking. Your words are typed **as you speak** into whatever window has focus: editor, browser, chat, terminal.
Speech recognition is local (faster-whisper), so audio never leaves your computer. It works on GNOME Wayland and X11.

## Setup (once)
```
./setup.sh
```
- Installs `faster-whisper` and `pyaudio` if they're missing. For the GPU: `pip install --no-deps openai-whisper more-itertools`
  (`--no-deps` keeps pip from replacing your GPU build of PyTorch).
- Adds a udev rule so your desktop user can use `/dev/uinput`, the virtual keyboard used for typing. This step needs `sudo`.
  The rule uses `uaccess`, so only the user logged in at the screen gets access.
- Binds **Ctrl+Alt+Space** in GNOME and starts VoiceType on login.

Then start it: `python3 voicetype.py &`. You can also just press the hotkey, which starts the app if it isn't running.

## Use
- **Ctrl+Alt+Space**: start listening (you hear a rising beep), then just talk. Words appear about 1 s after you say them.
  Press the hotkey again to stop, or stay quiet for 8 s and it stops by itself.

- The status pill at the bottom of the screen shows: grey = loading, green = ready, red = listening (with a level meter), amber = transcribing.
  Click it to start or stop, drag it to move it, and right-click it to hide it or quit.
- `python3 voicetype.py cancel` stops listening and drops any words not yet typed. Words already typed stay. `quit` exits the app.

### How live mode works
The last few seconds of audio are re-transcribed every 0.5 s. A word is typed only once two passes in a row agree
on it, so typed text never has to be erased. The newest word waits until the next word is confirmed, so its
punctuation can settle. A short pause (0.6 s) confirms the phrase except its last word. A longer pause (1.5 s)
finishes the sentence. Words that Whisper "predicts" before you say them, and stock phrases it invents in silence
(like "Thanks for watching!"), are filtered out.

**GPU:** if PyTorch and `openai-whisper` are installed and a GPU has at least 2 GB free, it runs there. It picks the
GPU with the most free memory and uses about 1.4 GB for `small.en`. Otherwise it uses faster-whisper on the CPU,
which works but lags more (about 2.5 s).

## Options
Pass these on the command line, or save them in `~/.config/voicetype/config.json`:

| option | default | |
|---|---|---|
| `--model` | `small.en` | `base.en` is faster; `medium.en` is more accurate; `small` or `large-v3` handle other languages |
| `--language` | `en` | `''` auto-detects the language (needs a multilingual model) |
| `--method` | `type` | `paste` = clipboard + Ctrl+V (any characters); `clipboard` = copy only |
| `--no-live` | | type everything once you stop, instead of while you speak |
| `--no-auto-stop` | | keep listening through any silence until the hotkey is pressed again |
| `device` (config) | `auto` | `gpu` or `cpu` |
| `--hotkey` | `<Primary><Alt>space` | used by `install`, e.g. `--hotkey '<Super>d'` |
| `--no-overlay`, `--no-sounds` | | |

Example config: `{"model": "base.en", "silence_seconds": 2.5, "trailing_space": true}`

## Notes
- Typing assumes a **US keyboard layout**. Characters that layout can't type are pasted through the clipboard.
- Without `/dev/uinput` access, the text is copied to the clipboard and a notification asks you to press Ctrl+V.
- `python3 voicetype.py test-typing` types a test sentence into the focused window after 3 s.
- Log file (when started by the hotkey or on login): `~/.cache/voicetype/voicetype.log`
- To remove everything: `python3 voicetype.py uninstall`, then `sudo rm /etc/udev/rules.d/60-voicetype-uinput.rules`.
