#!/usr/bin/env python3
"""
VoiceType - offline speech-to-text that types into whatever app has focus.

  python3 voicetype.py               start the app (loads the model, shows a small status pill)
  python3 voicetype.py toggle        start/stop dictation (bind this to a hotkey; launches the app if needed)
  python3 voicetype.py start|stop|cancel|quit
  python3 voicetype.py install       add the GNOME hotkey (Ctrl+Alt+Space) and start on login
  python3 voicetype.py uninstall     remove both
  python3 voicetype.py test-typing   type a test sentence into the focused window after 3 s

Speech recognition runs locally with faster-whisper; audio never leaves the machine.
Typing uses a virtual keyboard (/dev/uinput), which works on Wayland and X11.
"""
import argparse
import array
import fcntl
import json
import math
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import wave

APP = 'voicetype'
HERE = os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.environ.get('XDG_RUNTIME_DIR') or '/tmp'
SOCK = os.environ.get('VOICETYPE_SOCK') or os.path.join(RUNTIME, APP + '.sock')
CACHE = os.path.join(os.path.expanduser('~/.cache'), APP)
CONFIG_FILE = os.path.join(os.path.expanduser('~/.config'), APP, 'config.json')
DEFAULTS = {
    'model': 'small.en',        # tiny.en, base.en, small.en, medium.en, large-v3 (multilingual: drop .en)
    'language': 'en',
    'hotkey': '<Primary><Alt>space',
    'auto_stop': True,          # stop recording after a pause in speech
    'silence_seconds': 1.8,
    'max_seconds': 120,
    'trailing_space': True,     # so consecutive dictations don't run together
    'method': 'type',           # type (virtual keyboard) | paste (clipboard + Ctrl+V) | clipboard (copy only)
    'sounds': True,
    'overlay': True,
    'threads': 8,
    'device': 'auto',           # auto (GPU if one has free memory, else CPU) | gpu | cpu
    'live': True,               # type words while you speak (False = type everything after you stop)
    'live_step': 0.5,           # seconds of new audio between re-transcriptions
    'live_pause': 0.6,          # a short pause types the phrase except its last word
    'live_final_pause': 1.5,    # a longer pause types everything and starts a fresh phrase
    'live_window': 8.0,         # seconds of audio kept for context before sliding forward
    'live_idle_stop': 8.0,      # stop listening after this much silence (0 = only the hotkey stops it)
}
RATE = 16000
CHUNK = 480  # 30 ms


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        print('warning: bad config file', CONFIG_FILE, e)
    return cfg


def notify(title, body=''):
    if shutil.which('notify-send'):
        subprocess.Popen(['notify-send', '-a', 'VoiceType', '-i', 'audio-input-microphone', title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# Virtual keyboard via /dev/uinput (no dependencies)
# ---------------------------------------------------------------------------
UI_DEV_CREATE, UI_DEV_DESTROY = 0x5501, 0x5502
UI_SET_EVBIT, UI_SET_KEYBIT = 0x40045564, 0x40045565
EV_SYN, EV_KEY, SYN_REPORT = 0, 1, 0
KEY_ENTER, KEY_LEFTCTRL, KEY_LEFTSHIFT, KEY_TAB, KEY_V = 28, 29, 42, 15, 47

# US layout: char -> (keycode, shift)
KEYMAP = {}
for _row, _codes in (('1234567890', range(2, 12)), ('qwertyuiop', range(16, 26)),
                     ('asdfghjkl', range(30, 39)), ('zxcvbnm', range(44, 51))):
    for _ch, _code in zip(_row, _codes):
        KEYMAP[_ch] = (_code, False)
        if _ch.isalpha():
            KEYMAP[_ch.upper()] = (_code, True)
for _ch, _code in zip('!@#$%^&*()', range(2, 12)):
    KEYMAP[_ch] = (_code, True)
for _plain, _shifted, _code in (('-', '_', 12), ('=', '+', 13), ('[', '{', 26), (']', '}', 27),
                                (';', ':', 39), ("'", '"', 40), ('`', '~', 41), ('\\', '|', 43),
                                (',', '<', 51), ('.', '>', 52), ('/', '?', 53)):
    KEYMAP[_plain] = (_code, False)
    KEYMAP[_shifted] = (_code, True)
KEYMAP[' '] = (57, False)
KEYMAP['\n'] = (KEY_ENTER, False)
KEYMAP['\t'] = (KEY_TAB, False)

ASCII_FIX = {'\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"', '\u2013': '-', '\u2014': ' - ',
             '\u2026': '...', '\u00a0': ' ', '\u00d7': 'x'}


class VirtualKeyboard:
    def __init__(self):
        self.fd = os.open('/dev/uinput', os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_SYN)
        for code in range(1, 120):
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
        name = b'VoiceType virtual keyboard'
        # struct uinput_user_dev: name[80], input_id (4 x u16), ff_effects_max, abs arrays (4 x 64 int)
        dev = struct.pack('80s4HI256i', name, 0x06, 0x1209, 0x7654, 1, 0, *([0] * 256))
        os.write(self.fd, dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(0.6)  # let the compositor pick up the new device

    def _emit(self, etype, code, value):
        t = time.time()
        os.write(self.fd, struct.pack('llHHi', int(t), int((t % 1) * 1e6), etype, code, value))

    def _key(self, code, down):
        self._emit(EV_KEY, code, 1 if down else 0)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def tap(self, code, shift=False, ctrl=False, delay=0.004):
        if ctrl:
            self._key(KEY_LEFTCTRL, True)
        if shift:
            self._key(KEY_LEFTSHIFT, True)
        self._key(code, True)
        time.sleep(delay)
        self._key(code, False)
        if shift:
            self._key(KEY_LEFTSHIFT, False)
        if ctrl:
            self._key(KEY_LEFTCTRL, False)
        time.sleep(delay)

    def type_text(self, text):
        """Types text; returns any characters it could not type (non-US-keyboard characters)."""
        for ch in text:
            k = KEYMAP.get(ch)
            if k is None:
                return text[text.index(ch):]
            self.tap(*k)
        return ''

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
            os.close(self.fd)
        except OSError:
            pass


def to_typeable(text):
    text = ''.join(ASCII_FIX.get(c, c) for c in text)
    # strip accents where the base letter is ASCII (cafe for café); keep anything else as-is
    out = []
    for c in text:
        if ord(c) < 128:
            out.append(c)
        else:
            base = unicodedata.normalize('NFKD', c).encode('ascii', 'ignore').decode()
            out.append(base if base else c)
    text = ''.join(out)
    while '  ' in text:
        text = text.replace('  ', ' ')
    return text


def copy_to_clipboard(text):
    for cmd in (['wl-copy'], ['xclip', '-selection', 'clipboard'], ['xsel', '-ib']):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), timeout=3, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
    return False


class Typer:
    def __init__(self, method):
        self.method = method
        self.kb = None
        self.error = None
        if method in ('type', 'paste'):
            try:
                self.kb = VirtualKeyboard()
            except OSError as e:
                self.error = str(e)

    def output(self, text):
        """Returns a short description of what was done."""
        if self.kb is None:
            copy_to_clipboard(text)
            if self.method == 'clipboard':
                return 'copied'
            return 'nokb'
        if self.method == 'paste':
            if copy_to_clipboard(text):
                time.sleep(0.1)
                self.kb.tap(KEY_V, ctrl=True)
                return 'pasted'
        rest = self.kb.type_text(to_typeable(text))
        if rest:  # characters with no US key: paste the remainder
            if copy_to_clipboard(rest):
                time.sleep(0.1)
                self.kb.tap(KEY_V, ctrl=True)
        return 'typed'


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------
def rms(samples):
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples[::4]) / len(samples[::4]))


class quiet_stderr:
    """Silence C-level stderr (ALSA/JACK device-probe noise from PortAudio) inside the block."""

    def __enter__(self):
        sys.stderr.flush()
        self.saved = os.dup(2)
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 2)
        os.close(devnull)

    def __exit__(self, *exc):
        os.dup2(self.saved, 2)
        os.close(self.saved)


class Recorder(threading.Thread):
    """Records until stopped (or until a pause after speech when auto_stop is on)."""

    def __init__(self, cfg, events, sink=None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.events = events
        self.sink = sink  # LiveWorker: receives every chunk while recording
        self.stop_flag = threading.Event()
        self.cancel_flag = threading.Event()

    def run(self):
        import pyaudio
        frames = []
        heard_speech = False
        with quiet_stderr():
            pa = pyaudio.PyAudio()
            try:
                stream = pa.open(format=pyaudio.paInt16, channels=1, rate=RATE, input=True,
                                 frames_per_buffer=CHUNK)
            except Exception as e:
                stream = None
                error = e
        if stream is None:
            pa.terminate()
            self.events.put(('error', 'Microphone error: %s' % error))
            return
        try:
            noise = []
            silent_for = 0.0
            start = time.time()
            threshold = 500.0
            while not self.stop_flag.is_set() and not self.cancel_flag.is_set():
                data = stream.read(CHUNK, exception_on_overflow=False)
                frames.append(data)
                level = rms(array.array('h', data))
                if len(noise) < 8:  # first ~0.25 s calibrates the noise floor
                    noise.append(level)
                    if len(noise) == 8:
                        threshold = max(450.0, 3.0 * sorted(noise)[4])
                    if self.sink:
                        self.sink.feed(data, False)
                    continue
                speaking = level > threshold
                if self.sink:
                    self.sink.feed(data, speaking)
                if speaking:
                    heard_speech = True
                    silent_for = 0.0
                else:
                    silent_for += CHUNK / RATE
                self.events.put(('level', min(1.0, level / (threshold * 4))))
                elapsed = time.time() - start
                if self.sink:
                    idle = self.cfg['live_idle_stop']
                    if idle and silent_for >= idle:
                        break
                elif self.cfg['auto_stop']:
                    if heard_speech and silent_for >= self.cfg['silence_seconds']:
                        break
                    if not heard_speech and elapsed > 10:
                        break
                if elapsed > self.cfg['max_seconds']:
                    break
        finally:
            with quiet_stderr():
                stream.stop_stream()
                stream.close()
                pa.terminate()
        if self.cancel_flag.is_set():
            self.events.put(('cancelled', None))
        else:
            self.events.put(('audio', (b''.join(frames), heard_speech)))


# stock phrases Whisper invents in silence (learned from video subtitles)
TAIL_HALLUCINATIONS = [p.split() for p in (
    'thanks for watching', 'thank you for watching', 'thanks for listening', 'please subscribe',
    'like and subscribe', 'see you next time', 'see you in the next video', 'subtitles by the amara org community')]
HALLUCINATIONS = {'thank you.', 'thanks for watching!', 'thank you for watching.', 'you', 'bye.', '.', ''}


def pick_gpu(min_free=2 << 30):
    """Index of the CUDA/ROCm GPU with the most free memory, or None. Probed in a subprocess so this
    process can restrict itself to that GPU before importing torch."""
    code = ('import json, torch\n'
            'print(json.dumps([torch.cuda.mem_get_info(i)[0] for i in range(torch.cuda.device_count())]'
            ' if torch.cuda.is_available() else []))')
    try:
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=90)
        free = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return None
    if not free or max(free) < min_free:
        return None
    return max(range(len(free)), key=lambda i: free[i])


def max_tokens(pcm):
    # ~3 words/s of speech is ~5 tokens/s; generous headroom, but stops runaway repetition loops
    return min(220, int(len(pcm) / 2 / RATE * 8) + 16)


class Transcriber:
    """Whisper on the GPU (openai-whisper + PyTorch) when available, else faster-whisper on the CPU."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.backend = 'cpu'
        if cfg['device'] in ('auto', 'gpu'):
            try:
                import importlib.util
                if importlib.util.find_spec('whisper') and importlib.util.find_spec('torch'):
                    gpu = pick_gpu()
                    if gpu is not None:
                        os.environ['HIP_VISIBLE_DEVICES'] = os.environ['CUDA_VISIBLE_DEVICES'] = str(gpu)
                        import warnings
                        warnings.filterwarnings('ignore', category=UserWarning)
                        import whisper
                        self.model = whisper.load_model(cfg['model'], device='cuda')
                        self.backend = 'gpu:%d' % gpu
            except Exception as e:
                print('GPU backend unavailable (%s); using CPU' % e, file=sys.stderr)
            if self.backend == 'cpu' and cfg['device'] == 'gpu':
                print('No usable GPU found; using CPU', file=sys.stderr)
        if self.backend == 'cpu':
            from faster_whisper import WhisperModel
            self.model = WhisperModel(cfg['model'], device='cpu', compute_type='int8', cpu_threads=cfg['threads'])
        print('speech model %s on %s' % (cfg['model'], self.backend), flush=True)
        self.words(b'\0\0' * RATE)  # warm-up so the first real dictation is fast

    @staticmethod
    def _audio(pcm):
        import numpy as np
        return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0

    def _gpu(self, pcm, beam, prompt, words):
        extra = {'sample_len': max_tokens(pcm)} if words else {}
        return self.model.transcribe(
            self._audio(pcm), language=self.cfg['language'] or None, fp16=True, verbose=None,
            beam_size=beam if beam > 1 else None, temperature=0.0 if words else (0.0, 0.2, 0.4),
            word_timestamps=words, condition_on_previous_text=False, initial_prompt=prompt or None, **extra)

    def transcribe(self, pcm):
        if self.backend == 'cpu':
            segments, _ = self.model.transcribe(
                self._audio(pcm), language=self.cfg['language'] or None, beam_size=5, vad_filter=True,
                condition_on_previous_text=False, vad_parameters={'min_silence_duration_ms': 500})
            text = ' '.join(s.text.strip() for s in segments).strip()
        else:
            text = self._gpu(pcm, 5, '', False)['text'].strip()
        return '' if text.lower() in HALLUCINATIONS else text

    def words(self, pcm, beam=1, prompt=''):
        """[(start, end, word)] with timestamps in seconds; words carry their leading space."""
        out = []
        if self.backend == 'cpu':
            segments, _ = self.model.transcribe(
                self._audio(pcm), language=self.cfg['language'] or None, beam_size=beam, vad_filter=True,
                word_timestamps=True, condition_on_previous_text=False, initial_prompt=prompt or None,
                max_new_tokens=max_tokens(pcm), vad_parameters={'min_silence_duration_ms': 300})
            for seg in segments:
                for w in seg.words or ():
                    out.append((w.start, w.end, w.word))
        else:
            for seg in self._gpu(pcm, beam, prompt, True)['segments']:
                for w in seg.get('words', ()):
                    out.append((w['start'], w['end'], w['word']))
        # Whisper sometimes "predicts" words it hasn't heard yet (or loops); they get zero duration
        # pinned to the very end of the audio. Cut the hypothesis at the first such word.
        end = len(pcm) / 2 / RATE
        for i, (a, b, _) in enumerate(out):
            if b - a < 0.02 and a >= end - 0.2:
                return out[:i]
        return out


def _norm(word):
    return ''.join(c for c in word.lower() if c.isalnum() or c == "'")


def strip_tail_hallucination(words):
    norm = [_norm(w[2]) for w in words]
    for phrase in TAIL_HALLUCINATIONS:
        n = len(phrase)
        for start in range(max(0, len(norm) - n - 1), len(norm) - n + 1):
            if norm[start:start + n] == phrase:
                return words[:start]
    return words


class LiveWorker(threading.Thread):
    """Streaming dictation. Every `live_step` seconds the current audio window is re-transcribed;
    words are typed once two consecutive passes agree on them (typed text is never retracted).
    New words are found by aligning each pass's text with what was already typed from the window,
    which is far more reliable than word timestamps. A pause finalizes the phrase and starts a new
    window; long speech slides the window forward."""

    def __init__(self, cfg, transcriber, emit, events):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.tr = transcriber
        self.emit = emit          # callable(text) that types committed text
        self.events = events
        self.cond = threading.Condition()
        self.buf = bytearray()    # audio window (int16 PCM)
        self.flags = []           # per-chunk "speaking" flags for buf
        self.fresh = 0            # samples received since the last pass
        self.finishing = False
        self.cancelled = False
        self.win_words = []       # normalized words already typed whose audio is in the window
        self.pending = []         # previous pass's untyped words (for agreement)
        self.context = ''         # text typed before the window started (prompt for the model)
        self.text = ''            # everything typed this session
        self.passes = 0

    # called from the recorder thread
    def feed(self, data, speaking):
        with self.cond:
            self.buf += data
            self.flags.append(speaking)
            self.fresh += len(data) // 2
            self.cond.notify()

    def finish(self, cancel=False):
        with self.cond:
            self.finishing = True
            self.cancelled = cancel
            self.cond.notify()

    def _commit(self, words):
        text = ''.join(w[2] for w in words)
        if not self.text:
            text = text.lstrip()
        elif text and not text[0].isspace() and text[0].isalnum():
            text = ' ' + text
        if not text.strip():
            return
        self.emit(text)
        self.text += text
        self.win_words += [_norm(w[2]) for w in words]
        self.events.put(('live_text', self.text))

    def _align(self, hyp):
        """Index in hyp just past the words already typed from this window."""
        done = self.win_words
        if not done:
            return 0
        import difflib
        h = [_norm(w[2]) for w in hyp]
        best = None
        for a, b, size in difflib.SequenceMatcher(None, done, h, autojunk=False).get_matching_blocks():
            if size:
                best = (a, b, size)
        if best is None:
            return min(len(h), len(done))
        a, b, size = best
        return min(len(h), b + size + (len(done) - (a + size)))

    def _drop(self, chunks):
        with self.cond:
            del self.buf[:chunks * CHUNK * 2]
            del self.flags[:chunks]

    def run(self):
        step = int(RATE * self.cfg['live_step'])
        try:
            while True:
                with self.cond:
                    while not self.finishing and self.fresh < step:
                        self.cond.wait(0.1)
                    if self.cancelled:
                        return
                    final = self.finishing
                    snap = bytes(self.buf)
                    flags = list(self.flags)
                    self.fresh = 0
                n = len(flags)
                if not any(flags):  # nothing but silence in the window
                    if final:
                        return
                    keep = int(0.4 * RATE) // CHUNK
                    if n > keep:
                        self._drop(n - keep)
                    self.win_words, self.pending, self.context = [], [], self.text
                    continue
                trail = 0
                while trail < n and not flags[n - 1 - trail]:
                    trail += 1
                silent = trail * CHUNK / RATE
                pause = silent >= self.cfg['live_pause']
                closing = final or silent >= self.cfg['live_final_pause']
                hyp = self.tr.words(snap, beam=5 if (closing or pause) else 1, prompt=self.context[-200:])
                self.passes += 1
                last_speech = (n - trail) * CHUNK / RATE
                hyp = [w for w in hyp if w[0] < last_speech + 0.3]  # words "heard" in silence are hallucinations
                m = self._align(hyp)
                new = hyp[m:]
                if ''.join(w[2] for w in new).strip().lower() in HALLUCINATIONS:
                    new = []
                if closing:
                    commit = strip_tail_hallucination(new)
                    if commit and commit[-1][2].rstrip().endswith(('...', '\u2026')):
                        a, b, w = commit[-1]
                        commit[-1] = (a, b, w.rstrip().rstrip('.\u2026'))  # dictation rarely wants a trailing ellipsis
                else:
                    k = 0
                    while k < len(new) and k < len(self.pending) and new[k][2].strip() == self.pending[k]:
                        k += 1
                    if pause:  # speaker paused: agreed words are complete; still keep the last word open
                        k = min(k, len(new) - 1)
                    else:
                        k = max(0, k - 1)  # hold back the newest agreed word: its punctuation may still change
                    if k == 0 and len(snap) / 2 / RATE > 2.5 * self.cfg['live_window'] and len(new) > 2:
                        k = len(new) - 2  # passes keep disagreeing: force progress
                    commit = new[:k]
                self._commit(commit)
                self.pending = [] if closing else [w[2].strip() for w in new[len(commit):]]
                if final:
                    return
                if closing:  # phrase finished: start a fresh window after it
                    self._drop(n)
                    self.win_words, self.pending, self.context = [], [], self.text
                elif len(snap) / 2 / RATE > self.cfg['live_window'] and len(self.win_words) >= 2:
                    # slide forward: cut after the second-to-last typed word, keep the last as overlap
                    idx = m + len(commit) - 2
                    if 0 <= idx < len(hyp):
                        chunks = int(hyp[idx][1] * RATE) // CHUNK
                        if chunks > 0:
                            self._drop(chunks)
                            self.win_words = self.win_words[-1:]
                            cut = self.text.rstrip().rfind(' ')
                            self.context = self.text[:cut] if cut > 0 else ''
        except Exception as e:
            self.events.put(('error', 'Live transcription failed: %s' % e))
        finally:
            if not self.cancelled:
                self.events.put(('live_done', self.text))


def make_sounds():
    os.makedirs(CACHE, exist_ok=True)
    paths = {}
    for name, freqs in (('start', (660, 880)), ('stop', (880, 660)), ('error', (330, 220))):
        path = os.path.join(CACHE, name + '.wav')
        paths[name] = path
        if os.path.exists(path):
            continue
        sr = 22050
        samples = array.array('h')
        for f in freqs:
            n = int(sr * 0.07)
            for i in range(n):
                env = min(1.0, i / 200, (n - i) / 200)
                samples.append(int(9000 * env * math.sin(2 * math.pi * f * i / sr)))
        with wave.open(path, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(samples.tobytes())
    return paths


# ---------------------------------------------------------------------------
# Status overlay (a small pill that never takes keyboard focus)
# ---------------------------------------------------------------------------
class Overlay:
    COLORS = {'loading': '#7a7f8c', 'ready': '#4f9d69', 'listening': '#e0464e',
              'working': '#e0a84a', 'done': '#4f9d69', 'error': '#e0464e'}

    def __init__(self, app):
        import tkinter as tk
        self.tk = tk
        self.app = app
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)  # unmanaged window: the WM never gives it focus
        self.root.attributes('-topmost', True)
        try:
            self.root.attributes('-alpha', 0.94)
        except tk.TclError:
            pass
        bg = '#22252b'
        self.root.configure(bg=bg)
        frame = tk.Frame(self.root, bg=bg, padx=12, pady=7)
        frame.pack()
        self.canvas = tk.Canvas(frame, width=16, height=16, bg=bg, highlightthickness=0)
        self.dot = self.canvas.create_oval(2, 2, 14, 14, fill='#7a7f8c', outline='')
        self.canvas.pack(side='left')
        self.label = tk.Label(frame, text='Loading model…', fg='#e8e8e8', bg=bg, font=('Sans', 10))
        self.label.pack(side='left', padx=(8, 0))
        self.meter = tk.Canvas(frame, width=60, height=6, bg='#3a3e47', highlightthickness=0)
        self.bar = self.meter.create_rectangle(0, 0, 0, 6, fill='#e0464e', outline='')
        self.meter_shown = False
        for w in (frame, self.canvas, self.label, self.meter):
            w.bind('<ButtonPress-1>', self._press)
            w.bind('<B1-Motion>', self._drag)
            w.bind('<ButtonRelease-1>', self._release)
            w.bind('<Button-3>', self._menu)
        self.popup = tk.Menu(self.root, tearoff=0)
        self.popup.add_command(label='Start / stop dictation', command=lambda: app.command('toggle'))
        self.popup.add_command(label='Hide (hotkey still works)', command=self.root.withdraw)
        self.popup.add_separator()
        self.popup.add_command(label='Quit VoiceType', command=lambda: app.command('quit'))
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry('+%d+%d' % (sw // 2 - 120, sh - 110))
        self.root.deiconify()
        self._drag_start = None
        self._moved = False

    def _press(self, e):
        self._drag_start = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())
        self._moved = False

    def _drag(self, e):
        if self._drag_start:
            self._moved = True
            self.root.geometry('+%d+%d' % (e.x_root - self._drag_start[0], e.y_root - self._drag_start[1]))

    def _release(self, e):
        if not self._moved:
            self.app.command('toggle')
        self._drag_start = None

    def _menu(self, e):
        self.popup.tk_popup(e.x_root, e.y_root)

    def set(self, state, text):
        self.canvas.itemconfigure(self.dot, fill=self.COLORS.get(state, '#7a7f8c'))
        self.label.configure(text=text)
        show_meter = state == 'listening'
        if show_meter != self.meter_shown:
            if show_meter:
                self.meter.pack(side='left', padx=(10, 0))
            else:
                self.meter.pack_forget()
            self.meter_shown = show_meter
        if state != 'loading' and not self.root.winfo_viewable() and state in ('listening', 'error'):
            self.root.deiconify()

    def level(self, v):
        self.meter.coords(self.bar, 0, 0, int(60 * v), 6)

    def run(self, poll):
        def tick():
            poll()
            self.root.after(30, tick)
        self.root.after(30, tick)
        self.root.mainloop()

    def close(self):
        self.root.quit()


class NoOverlay:
    def set(self, state, text):
        print('[%s] %s' % (state, text), flush=True)

    def level(self, v):
        pass

    def run(self, poll):
        while True:
            poll()
            time.sleep(0.03)

    def close(self):
        raise SystemExit(0)


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
def short(text, n=48):
    return text if len(text) <= n else text[:n - 1] + '…'


def hotkey_label(hk):
    return hk.replace('<Primary>', 'Ctrl+').replace('<Control>', 'Ctrl+').replace('<Alt>', 'Alt+') \
        .replace('<Super>', 'Super+').replace('<Shift>', 'Shift+').replace('space', 'Space')


class App:
    def __init__(self, cfg, start_recording=False):
        self.cfg = cfg
        self.events = queue.Queue()
        self.state = 'loading'
        self.recorder = None
        self.live = None
        self.transcriber = None
        self.pending_start = start_recording
        self.sounds = make_sounds() if cfg['sounds'] and shutil.which('paplay') else {}
        self.ui = None
        try:
            self.ui = Overlay(self) if cfg['overlay'] else NoOverlay()
        except Exception as e:
            print('overlay unavailable (%s); running headless' % e)
            self.ui = NoOverlay()
        self.typer = Typer(cfg['method'])
        if self.typer.error:
            notify('VoiceType can\'t type into apps yet',
                   'No access to /dev/uinput, so text will be copied to the clipboard instead. '
                   'Run setup.sh once to fix this.')
        self.ui.set('loading', 'Loading speech model (%s)…' % cfg['model'])
        threading.Thread(target=self._load_model, daemon=True).start()
        threading.Thread(target=self._serve, daemon=True).start()

    def play(self, name):
        p = self.sounds.get(name)
        if p:
            subprocess.Popen(['paplay', p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _load_model(self):
        try:
            t = Transcriber(self.cfg)
            self.events.put(('model', t))
        except Exception as e:
            self.events.put(('fatal', 'Could not load model %s: %s' % (self.cfg['model'], e)))

    def _serve(self):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK)
        os.chmod(SOCK, 0o600)
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            with conn:
                cmd = conn.recv(64).decode().strip()
                self.command(cmd)
                conn.sendall(b'ok\n')

    def command(self, cmd):
        self.events.put(('cmd', cmd))

    def ready_text(self):
        return 'Ready · %s to dictate' % hotkey_label(self.cfg['hotkey'])

    # -- event handling (runs on the UI thread) -----------------------------
    def poll(self):
        try:
            while True:
                kind, val = self.events.get_nowait()
                self.handle(kind, val)
        except queue.Empty:
            pass

    def handle(self, kind, val):
        if kind == 'cmd':
            if val == 'quit':
                self.shutdown()
            elif val == 'toggle':
                if self.state == 'listening':
                    self.stop()
                elif self.state in ('ready', 'done', 'error'):
                    self.start()
                elif self.state == 'loading':
                    self.pending_start = not self.pending_start
            elif val == 'start' and self.state in ('ready', 'done', 'error'):
                self.start()
            elif val == 'stop' and self.state == 'listening':
                self.stop()
            elif val == 'cancel' and self.state in ('listening', 'working'):
                if self.recorder:
                    self.recorder.cancel_flag.set()
                if self.live:
                    self.live.finish(cancel=True)
        elif kind == 'model':
            self.transcriber = val
            self.state = 'ready'
            self.ui.set('ready', self.ready_text())
            if self.pending_start:
                self.start()
        elif kind == 'level' and self.state == 'listening':
            self.ui.level(val)
        elif kind == 'live_text' and self.state == 'listening':
            self.ui.set('listening', '… ' + val[-46:].lstrip())
        elif kind == 'audio' and self.live:
            self.play('stop')
            self.state = 'working'
            self.ui.set('working', 'Finishing…')
            self.live.finish()
        elif kind == 'live_done':
            self.live = None
            text = val.strip()
            how = 'typed'
            if text:
                if self.typer.kb is None:
                    copy_to_clipboard(text)
                    how = 'copied' if self.cfg['method'] == 'clipboard' else 'nokb'
                elif self.cfg['trailing_space']:
                    self.typer.output(' ')
            if self.state != 'error':
                self.handle('result', (how, text))
        elif kind == 'audio':
            pcm, heard = val
            self.play('stop')
            if not heard or len(pcm) < RATE * 2 * 0.3:
                self.state = 'ready'
                self.ui.set('ready', 'Didn\'t hear anything · ' + hotkey_label(self.cfg['hotkey']))
                return
            self.state = 'working'
            self.ui.set('working', 'Transcribing…')
            threading.Thread(target=self._transcribe_and_type, args=(pcm,), daemon=True).start()
        elif kind == 'cancelled':
            self.live = None
            self.play('stop')
            self.state = 'ready'
            self.ui.set('ready', 'Cancelled · ' + hotkey_label(self.cfg['hotkey']))
        elif kind == 'result':
            how, text = val
            self.state = 'done'
            if not text:
                self.ui.set('ready', 'No speech recognised · ' + hotkey_label(self.cfg['hotkey']))
            elif how == 'nokb':
                self.ui.set('done', 'Copied (press Ctrl+V): ' + short(text, 36))
            elif how == 'copied':
                self.ui.set('done', 'Copied: ' + short(text))
            else:
                self.ui.set('done', '✓ ' + short(text))
        elif kind == 'error':
            self.play('error')
            self.state = 'error'
            self.ui.set('error', val)
            notify('VoiceType', val)
        elif kind == 'fatal':
            self.ui.set('error', val)
            notify('VoiceType error', val)
            print(val, file=sys.stderr)

    def start(self):
        self.state = 'listening'
        self.play('start')
        if self.cfg['live']:
            self.ui.set('listening', 'Listening · words appear as you speak')
            self.live = LiveWorker(self.cfg, self.transcriber, self._live_emit, self.events)
            self.live.start()
            self.recorder = Recorder(self.cfg, self.events, sink=self.live)
        else:
            auto = ' (pauses end it)' if self.cfg['auto_stop'] else ''
            self.ui.set('listening', 'Listening%s…' % auto)
            self.recorder = Recorder(self.cfg, self.events)
        self.recorder.start()

    def _live_emit(self, text):
        # runs on the live worker thread; without a virtual keyboard the text is copied at the end
        if self.typer.kb is not None:
            self.typer.output(text)

    def stop(self):
        self.ui.set('working', 'Finishing…')
        self.recorder.stop_flag.set()

    def _transcribe_and_type(self, pcm):
        stopped = time.time()
        try:
            text = self.transcriber.transcribe(pcm)
        except Exception as e:
            self.events.put(('error', 'Transcription failed: %s' % e))
            return
        if text and self.cfg['trailing_space'] and not text.endswith((' ', '\n')):
            text += ' '
        how = 'none'
        if text:
            # give the user time to release the hotkey's modifier keys before we type
            wait = 0.35 - (time.time() - stopped)
            if wait > 0:
                time.sleep(wait)
            try:
                how = self.typer.output(text)
            except OSError as e:
                self.events.put(('error', 'Typing failed: %s' % e))
                return
        self.events.put(('result', (how, text.strip())))

    def shutdown(self):
        if self.recorder:
            self.recorder.cancel_flag.set()
        if self.typer.kb:
            self.typer.kb.close()
        try:
            os.unlink(SOCK)
        except OSError:
            pass
        self.ui.close()

    def run(self):
        try:
            self.ui.run(self.poll)
        finally:
            try:
                os.unlink(SOCK)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def send(cmd):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(SOCK)
        s.sendall(cmd.encode() + b'\n')
        s.recv(16)
        s.close()
        return True
    except OSError:
        return False


def running():
    return send('ping')


def launch_background(extra=()):
    log = open(os.path.join(CACHE, 'voicetype.log'), 'a')
    subprocess.Popen([sys.executable, os.path.abspath(__file__), 'run'] + list(extra),
                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)


KB_BASE = 'org.gnome.settings-daemon.plugins.media-keys'
KB_PATH = '/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/voicetype/'


def gs(*args):
    return subprocess.run(['gsettings'] + list(args), capture_output=True, text=True, check=True).stdout.strip()


def current_bindings():
    raw = gs('get', KB_BASE, 'custom-keybindings')
    if raw.startswith('@as'):
        return []
    import ast
    return list(ast.literal_eval(raw))


def install(cfg):
    if not shutil.which('gsettings'):
        print('gsettings not found: bind this command to a hotkey in your desktop settings:')
        print('   %s %s toggle' % (sys.executable, os.path.abspath(__file__)))
        return
    cmd = '%s %s toggle' % (sys.executable, os.path.abspath(__file__))
    paths = current_bindings()
    if KB_PATH not in paths:
        paths.append(KB_PATH)
        gs('set', KB_BASE, 'custom-keybindings', str(paths))
    schema = KB_BASE + '.custom-keybinding:' + KB_PATH
    gs('set', schema, 'name', 'VoiceType dictation')
    gs('set', schema, 'command', cmd)
    gs('set', schema, 'binding', cfg['hotkey'])
    print('Hotkey %s -> %s' % (hotkey_label(cfg['hotkey']), cmd))
    auto_dir = os.path.expanduser('~/.config/autostart')
    os.makedirs(auto_dir, exist_ok=True)
    with open(os.path.join(auto_dir, 'voicetype.desktop'), 'w') as f:
        f.write('[Desktop Entry]\nType=Application\nName=VoiceType\nComment=Offline dictation\n'
                'Exec=%s %s run\nIcon=audio-input-microphone\nX-GNOME-Autostart-enabled=true\n'
                % (sys.executable, os.path.abspath(__file__)))
    print('Starts automatically on login (~/.config/autostart/voicetype.desktop)')


def uninstall():
    if shutil.which('gsettings'):
        paths = [p for p in current_bindings() if p != KB_PATH]
        gs('set', KB_BASE, 'custom-keybindings', str(paths))
        subprocess.run(['gsettings', 'reset-recursively', KB_BASE + '.custom-keybinding:' + KB_PATH],
                       capture_output=True)
    try:
        os.unlink(os.path.expanduser('~/.config/autostart/voicetype.desktop'))
    except FileNotFoundError:
        pass
    print('Removed hotkey and autostart entry.')


def main():
    p = argparse.ArgumentParser(description='Offline dictation that types into the focused app.')
    p.add_argument('command', nargs='?', default='run',
                   choices=['run', 'toggle', 'start', 'stop', 'cancel', 'quit', 'install', 'uninstall', 'test-typing'])
    p.add_argument('--model', help='Whisper model, e.g. base.en (faster) or medium.en (more accurate)')
    p.add_argument('--language', help="spoken language code, e.g. en, de, es; '' to auto-detect")
    p.add_argument('--method', choices=['type', 'paste', 'clipboard'])
    p.add_argument('--hotkey', help="GNOME accelerator for install, e.g. '<Super>d'")
    p.add_argument('--no-auto-stop', action='store_true', help='keep recording until the hotkey is pressed again')
    p.add_argument('--no-live', action='store_true', help='type everything at the end instead of while speaking')
    p.add_argument('--no-overlay', action='store_true')
    p.add_argument('--no-sounds', action='store_true')
    p.add_argument('--start-recording', action='store_true', help=argparse.SUPPRESS)
    a = p.parse_args()

    cfg = load_config()
    for k in ('model', 'language', 'method', 'hotkey'):
        if getattr(a, k) is not None:
            cfg[k] = getattr(a, k)
    if a.no_auto_stop:
        cfg['auto_stop'] = False
        cfg['live_idle_stop'] = 0
    if a.no_live:
        cfg['live'] = False
    if a.no_overlay:
        cfg['overlay'] = False
    if a.no_sounds:
        cfg['sounds'] = False
    os.makedirs(CACHE, exist_ok=True)

    if a.command == 'install':
        install(cfg)
        return
    if a.command == 'uninstall':
        uninstall()
        return
    if a.command == 'test-typing':
        kb = VirtualKeyboard()
        for i in (3, 2, 1):
            print('typing into the focused window in %d…' % i, flush=True)
            time.sleep(1)
        kb.type_text('Hello from VoiceType! Testing 1, 2, 3: (quotes) "ok" & 100% <done>?')
        kb.close()
        return
    if a.command in ('toggle', 'start', 'stop', 'cancel', 'quit'):
        if send(a.command):
            return
        if a.command in ('toggle', 'start'):
            launch_background(['--start-recording'])
        return

    # run
    if running():
        print('VoiceType is already running.')
        return
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    App(cfg, start_recording=a.start_recording).run()


if __name__ == '__main__':
    main()
